"""Validation tests for the first-party thin-shell plugin plugins/orca-riglock."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from typing import Any

from riglock.events import _check_root
from riglock.storage.store import StateStore
from riglock.tasks import claims, lander
from riglock.tasks.ledger import repo_state_dir

REPO_ROOT = Path(__file__).resolve().parent.parent
PLUGIN_DIR = REPO_ROOT / "plugins" / "orca-riglock"
TSC_JS = REPO_ROOT / "node_modules" / "typescript" / "bin" / "tsc"


def _load_json(path: Path) -> dict[str, Any]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(raw, dict)
    return raw


def _run_build(env: dict[str, str]) -> None:
    node = shutil.which("node")
    assert node is not None
    proc = subprocess.run(
        [node, str(TSC_JS), "-p", str(PLUGIN_DIR / "tsconfig.json")],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
        env=env,
    )
    if proc.returncode != 0:
        raise AssertionError(f"tsc build failed:\n{proc.stdout}\n{proc.stderr}")


class OrcaRigLockPluginTests(unittest.TestCase):
    def test_manifest_and_thin_shell_contract(self) -> None:
        manifest_path = PLUGIN_DIR / "orca-plugin.json"
        self.assertTrue(manifest_path.is_file(), "orca-plugin.json must exist")
        self.assertFalse((PLUGIN_DIR / "plugin.json").exists(), "legacy plugin.json must be removed")

        manifest = _load_json(manifest_path)
        pkg_json = _load_json(PLUGIN_DIR / "package.json")

        self.assertEqual(manifest["manifestVersion"], 2)
        self.assertEqual(manifest["id"], "orca-riglock")
        self.assertEqual(manifest["execution"], "trusted-worker")
        self.assertEqual(manifest["main"], "src/worker.ts")

        self.assertEqual(pkg_json.get("dependencies", {}), {})
        self.assertEqual(pkg_json.get("devDependencies", {}), {})

        contributes = manifest["contributes"]
        self.assertEqual(len(contributes["statusBarItems"]), 1)
        self.assertEqual(len(contributes["panels"]), 1)
        self.assertEqual(contributes["panels"][0]["ui"], "components")

        orca = shutil.which("orca")
        if orca:
            env = os.environ.copy()
            env["NO_COLOR"] = "1"
            for subcmd in ("validate", "check"):
                proc = subprocess.run(
                    [orca, "plugin", subcmd, str(PLUGIN_DIR), "--json"],
                    cwd=str(REPO_ROOT),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=60,
                    check=False,
                    env=env,
                )
                self.assertEqual(
                    proc.returncode,
                    0,
                    f"orca plugin {subcmd} failed:\n{proc.stdout}\n{proc.stderr}",
                )
                payload = json.loads(proc.stdout)
                self.assertTrue(payload.get("ok"))
                self.assertTrue(payload["result"]["valid"])
                self.assertEqual(payload["result"]["errors"], [])
                if subcmd == "check":
                    self.assertEqual(payload["result"]["panels"][0]["issues"], [])
                    self.assertEqual(payload["result"]["panels"][0]["warnings"], [])

    def test_state_dir_unicode_and_legacy_env_parity(self) -> None:
        node = shutil.which("node")
        if not node or not TSC_JS.is_file():
            self.skipTest("node or local TypeScript compiler unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            unicode_repo = Path(tmp) / "café"
            unicode_repo.mkdir()
            legacy_root = Path(tmp) / "legacy-state"
            env = os.environ.copy()
            env["NO_COLOR"] = "1"
            env.pop("RIGLOCK_TASK_STATE_ROOT", None)
            env["PED_TASK_STATE_ROOT"] = str(legacy_root)

            _run_build(env)

            prev = os.environ.pop("RIGLOCK_TASK_STATE_ROOT", None)
            prev_legacy = os.environ.get("PED_TASK_STATE_ROOT")
            os.environ["PED_TASK_STATE_ROOT"] = str(legacy_root)
            try:
                py_checks_dir = _check_root(unicode_repo)
            finally:
                if prev is not None:
                    os.environ["RIGLOCK_TASK_STATE_ROOT"] = prev
                if prev_legacy is None:
                    os.environ.pop("PED_TASK_STATE_ROOT", None)
                else:
                    os.environ["PED_TASK_STATE_ROOT"] = prev_legacy

            js = (
                "import { resolveChecksDir, buildScrubbedEnv } from './dist/stateReader.js';"
                f"const env = buildScrubbedEnv(process.env);"
                f"console.log(JSON.stringify({{ dir: resolveChecksDir({json.dumps(str(unicode_repo))}, env), legacy: env.PED_TASK_STATE_ROOT }}));"
            )
            proc = subprocess.run(
                [node, "--input-type=module", "-e", js],
                cwd=str(PLUGIN_DIR),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
                check=False,
                env=env,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            out = json.loads(proc.stdout.strip())
            self.assertEqual(out["legacy"], str(legacy_root))
            self.assertEqual(Path(out["dir"]).resolve(), py_checks_dir.resolve())

    def test_read_only_refresh_does_not_write_ledger_or_state_db(self) -> None:
        node = shutil.which("node")
        if not node or not TSC_JS.is_file():
            self.skipTest("node or local TypeScript compiler unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "staged-repo"
            state_root = Path(tmp) / "state-root"
            repo.mkdir()
            state_root.mkdir()
            subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
            sample = repo / "hello.txt"
            sample.write_text("hello\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "hello.txt"], check=True)

            env = os.environ.copy()
            env["NO_COLOR"] = "1"
            env["RIGLOCK_TASK_STATE_ROOT"] = str(state_root)
            env["PYTHONPATH"] = str(REPO_ROOT)
            _run_build(env)

            bad_combo = subprocess.run(
                [sys.executable, "-B", "-m", "riglock", "check", "--repo", str(repo), "--read-only", "--fix"],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
                env=env,
            )
            self.assertEqual(bad_combo.returncode, 2)

            bad_spine = subprocess.run(
                [sys.executable, "-B", "-m", "riglock", "check", "--repo", str(repo), "--spine", "bitelock", "--read-only"],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
                env=env,
            )
            self.assertEqual(bad_spine.returncode, 2)

            js = (
                "import { SilentRefreshHook } from './dist/index.js';"
                f"const hook = new SilentRefreshHook({{"
                f"  repoPath: {json.dumps(str(repo))},"
                f"  cliCommand: {json.dumps(sys.executable)},"
                f"  cliPrefixArgs: ['-B', '-m', 'riglock'],"
                f"  timeoutMs: 15000,"
                f"}});"
                "const res = await hook.refresh();"
                "console.log(JSON.stringify({ status: res.chip.status, error: res.snapshot.check.error, claimsOk: res.snapshot.claims.ok, landOk: res.snapshot.land.ok }));"
            )
            proc = subprocess.run(
                [node, "--input-type=module", "-e", js],
                cwd=str(PLUGIN_DIR),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
                check=False,
                env=env,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            out = json.loads(proc.stdout.strip())
            self.assertEqual(out["status"], "PASS", out.get("error"))
            self.assertTrue(out["claimsOk"])
            self.assertTrue(out["landOk"])
            self.assertEqual(list(state_root.rglob("*")), [])
            self.assertFalse((repo / ".riglock" / "state.db").exists())

    # // CHANGED Test existing WAL state and an interrupted ledger through the live hook.
    def test_existing_state_is_read_only(self) -> None:
        node = shutil.which("node")
        if not node or not TSC_JS.is_file():
            self.skipTest("node or local TypeScript compiler unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            root = Path(tmp) / "state"
            env = dict(os.environ, PYTHONPATH=str(REPO_ROOT), RIGLOCK_TASK_STATE_ROOT=str(root))
            _run_build(env)
            db = repo / ".riglock" / "state.db"
            store = StateStore(db)
            claims._ensure_table(store)
            lander._ensure_table(store)
            directory = repo_state_dir(repo, root) / "checks"
            directory.mkdir(parents=True)
            (directory / "events.lock").touch()
            js = (
                "import { SilentRefreshHook } from './dist/index.js';"
                f"const hook = new SilentRefreshHook({{repoPath:{json.dumps(str(repo))},"
                f"cliCommand:{json.dumps(sys.executable)},cliPrefixArgs:['-B','-m','riglock'],timeoutMs:15000}});"
                "const {snapshot:s}=await hook.refresh();"
                "console.log(JSON.stringify([s.claims.ok,s.land.ok,s.stats.ledgerVerified]));"
            )
            before = db.read_bytes()
            output = subprocess.check_output(
                [node, "--input-type=module", "-e", js], cwd=PLUGIN_DIR, env=env, timeout=30
            )
            ok_claims, ok_land, verified = json.loads(output)
            self.assertTrue(ok_claims and ok_land)
            self.assertIsNot(verified, True)
            self.assertEqual(list(directory.iterdir()), [directory / "events.lock"])
            self.assertEqual(list(db.parent.iterdir()), [db])
            self.assertEqual(db.read_bytes(), before)

    def test_active_wal_is_visible_without_modifying_sidecars(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "state.db"
            claims._ensure_table(StateStore(db))
            with closing(sqlite3.connect(db)) as writer:
                writer.execute("INSERT INTO scope_claims VALUES ('a','test','1','[]',0,99,'active')")
                writer.commit()
                before = {p: p.read_bytes() for p in db.parent.iterdir()}
                self.assertIn(db.with_name("state.db-wal"), before)
                rows = claims.list_claims(tmp, db_path=db, now=1)
                self.assertEqual([row["claim_id"] for row in rows], ["a"])
                self.assertEqual({p: p.read_bytes() for p in db.parent.iterdir()}, before)

    def test_typescript_strict_typecheck_and_node_tests(self) -> None:
        node = shutil.which("node")
        if not node or not TSC_JS.is_file():
            self.skipTest("node or local TypeScript compiler unavailable")

        env = os.environ.copy()
        env["NO_COLOR"] = "1"

        for cfg in ("tsconfig.json", "tsconfig.test.json"):
            proc = subprocess.run(
                [node, str(TSC_JS), "-p", str(PLUGIN_DIR / cfg), "--noEmit"],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
                check=False,
                env=env,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"tsc --noEmit failed for {cfg}:\n{proc.stdout}\n{proc.stderr}",
            )

        build_proc = subprocess.run(
            [node, str(TSC_JS), "-p", str(PLUGIN_DIR / "tsconfig.test.json")],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            check=False,
            env=env,
        )
        self.assertEqual(
            build_proc.returncode,
            0,
            f"tsc build failed:\n{build_proc.stdout}\n{build_proc.stderr}",
        )

        test_file = PLUGIN_DIR / "dist" / "test-build" / "test" / "plugin.test.js"
        test_proc = subprocess.run(
            [node, "--test", str(test_file)],
            cwd=str(PLUGIN_DIR),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            check=False,
            env=env,
        )
        self.assertEqual(
            test_proc.returncode,
            0,
            f"node --test failed:\n{test_proc.stdout}\n{test_proc.stderr}",
        )

        npm = shutil.which("npm")
        if npm:
            pack = subprocess.run(
                [npm, "pack", "--dry-run", "--json"],
                cwd=str(PLUGIN_DIR),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
                check=False,
                env=env,
            )
            self.assertEqual(pack.returncode, 0, pack.stderr)
            files = [entry["path"] for entry in json.loads(pack.stdout)[0]["files"]]
            pkg = _load_json(PLUGIN_DIR / "package.json")
            for target in (pkg["main"], pkg["types"], *pkg["exports"]["."].values()):  # // CHANGED
                self.assertIn(target.removeprefix("./"), files)
            self.assertFalse(
                any("test-build" in p or ".check." in p or ".test." in p for p in files),
                f"test artifacts leaked into npm pack: {files}",
            )


if __name__ == "__main__":
    unittest.main()
