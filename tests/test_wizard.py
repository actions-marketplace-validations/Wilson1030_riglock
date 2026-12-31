"""Tests for RigLock Python/Node wizards, parity, UTF-8 transport, and safety checks."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from riglock.adapters import install_host_adapter
from riglock.cli import main as cli_main
from riglock.dispatch import DispatchError
from riglock.harnesses import git_gate
from riglock.lifecycle import run_doctor, run_uninstall
from riglock.solver import solve_tiers
from riglock.wizard import apply_configuration, resolve_wizard_defaults, run_wizard

REPO_ROOT = Path(__file__).resolve().parent.parent


class TestWizard(unittest.TestCase):
    def setUp(self) -> None:
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        root = Path(state.name)
        env = patch.dict(os.environ, {
            "LOCALAPPDATA": str(root / "local"), "XDG_CACHE_HOME": str(root / "cache"),
            "CODEX_HOME": str(root / "codex"),
            "RIGLOCK_HOME": str(root / "riglock_home"),
            "RIGLOCK_NO_UPDATE_CHECK": "1",
        })
        env.start()
        self.addCleanup(env.stop)

    def test_dry_run_reconfigure_writes_no_model_cache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "workspace"
            (target / ".riglock").mkdir(parents=True)
            (target / ".riglock" / "manifest.json").write_text(json.dumps({"model_tiers": {"TIER_BUILD": {
                "provider": "openai", "agent": "codex", "model": "gpt-6.2-sol", "effort": "medium"}}}), encoding="utf-8")
            state = root / "state"
            with (
                patch.dict(os.environ, {"LOCALAPPDATA": str(state), "XDG_CACHE_HOME": str(state)}),
                patch("riglock.models.shutil.which", return_value="orca"),
                patch("riglock.models._probe", return_value={"codex": []}),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                res = run_wizard(theme="blue", no_color=True, assume_yes=True, preset="dual",
                                 dry_run=True, target_dir=str(target), host="generic")
            self.assertEqual(res["status"], "ok")
            self.assertEqual(list(state.rglob("*.json")) if state.exists() else [], [])

    def test_python_optional_actions_require_interactive_init(self) -> None:
        cases = ((True, False, True, "", False), (False, True, True, "", False),
                 (False, False, False, "", False), (False, False, True, "1", False),
                 (False, False, True, "", True))
        for yes, dry, tty, ci, offered in cases:
            with self.subTest(yes=yes, dry=dry, tty=tty, ci=ci), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                target = root / "workspace"
                target.mkdir()
                env = {"RIGLOCK_HMAC_KEY_FILE": str(root / "key"), "CI": ci}
                defaults = resolve_wizard_defaults(target_dir=str(target), host="generic", preset="gate-only")
                defaults["env"]["tools"]["bitelock"]["available"] = False
                with (
                    contextlib.redirect_stdout(io.StringIO()) as out,
                    patch.dict(os.environ, env),
                    patch.object(sys.stdin, "isatty", return_value=tty),
                    patch.object(out, "isatty", return_value=tty),
                    patch("riglock.wizard.resolve_wizard_defaults", return_value=defaults),
                    patch("riglock.wizard.WizardUI.prompt_text", return_value=str(target)),
                    patch("riglock.wizard.WizardUI.select_one", side_effect=lambda _, options, index: (options[index][0], False)),
                    patch("riglock.wizard.WizardUI.select_multi", return_value=([], False)),
                    patch("riglock.wizard._confirm_optional", return_value=True) as confirm,
                    patch("riglock.wizard._install_bitelock") as install,
                    patch("riglock.wizard._star_riglock") as star,
                ):
                    result = run_wizard(assume_yes=yes, dry_run=dry, install_hook=False)
                self.assertEqual(result["status"], "ok")
                self.assertEqual(confirm.call_count, 2 if offered else 0)
                self.assertEqual(install.call_count, int(offered))
                self.assertEqual(star.call_count, int(offered))

    def test_node_optional_actions_are_skipped_in_automation(self) -> None:
        node = shutil.which("node")
        entry = REPO_ROOT / "dist" / "wizard.js"
        if not node or not entry.is_file():
            self.skipTest("Node or compiled wizard is unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            loader = root / "mock-prompts.mjs"
            loader.write_text("""
const mock = `
export function intro() {}
export function note() {}
export function outro() {}
export const isCancel = () => false;
export const text = async options => options.initialValue;
export const select = async options => options.initialValue ?? options.options[0].value;
export const multiselect = async options => options.initialValues;
export const log = { info() {} };
export const spinner = () => ({start() {}, stop() {}});
export const confirm = () => { throw Error("Unexpected optional action prompt"); };
`;
export function resolve(name, context, next) {
  return name === "@clack/prompts" ? {url: "data:text/javascript," + encodeURIComponent(mock), shortCircuit: true}
    : next(name, context);
}
""", encoding="utf-8")
            script = """
import childProcess from 'node:child_process';
import { syncBuiltinESMExports } from 'node:module';
childProcess.spawn = () => { throw Error('Unexpected optional subprocess'); };
syncBuiltinESMExports();
const [entry, targetDir, mode] = process.argv.slice(1);
process.stdin.isTTY = process.stdout.isTTY = mode !== 'non-tty';
const {runNodeWizard} = await import(entry);
process.exitCode = await runNodeWizard({targetDir, host: 'generic', preset: 'gate-only',
  installHook: false, noColor: true, yes: mode === 'yes', dryRun: mode === 'dry-run'});
"""
            for mode in ("yes", "dry-run", "non-tty", "ci"):
                with self.subTest(mode=mode):
                    target = root / mode
                    target.mkdir()
                    env = {**os.environ, "RIGLOCK_HMAC_KEY_FILE": str(root / "key"), "CI": "1" if mode == "ci" else ""}
                    run = subprocess.run(
                        [node, "--experimental-loader", loader.as_uri(), "--input-type=module", "-e", script,
                         entry.as_uri(), str(target), mode],
                        env=env, cwd=REPO_ROOT, capture_output=True, timeout=30, encoding="utf-8",
                    )
                    self.assertEqual(run.returncode, 0, run.stderr)

    def test_dry_run_creates_no_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "workspace"
            target.mkdir()
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli_main([
                    "init",
                    "--yes",
                    "--dry-run",
                    "--preset",
                    "dual",
                    "--host",
                    "codex",
                    "--target-dir",
                    str(target),
                    "--no-color",
                ])
            self.assertEqual(rc, 0)
            self.assertFalse((target / "AGENTS.md").exists())
            self.assertFalse((target / ".riglock").exists())
            self.assertIn("RigLock Init - Local Only · Zero Telemetry", buf.getvalue())
            self.assertIn("[dry-run] No target configuration files modified", buf.getvalue())
            self.assertIn("Dry-run complete", buf.getvalue())

    def test_theme_blue_purple_and_no_color(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "ws"
            target.mkdir()

            for theme in ("blue", "purple"):
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    res = run_wizard(
                        theme=theme,
                        no_color=True,
                        assume_yes=True,
                        preset="gate-only",
                        dry_run=True,
                        target_dir=str(target),
                        host="generic",
                    )
                self.assertEqual(res["status"], "ok")
                self.assertNotIn("\x1b[", buf.getvalue())

    def test_pre_write_hmac_validation_writes_zero_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
            unsafe_key = repo / "inside_repo.key"

            with patch.dict(os.environ, {"RIGLOCK_HMAC_KEY_FILE": str(unsafe_key)}, clear=False):
                with self.assertRaises(DispatchError) as ctx:
                    apply_configuration(
                        host="codex",
                        target_dir=repo,
                        solved=solve_tiers(["anthropic", "openai"]),
                        dry_run=False,
                    )
                self.assertEqual(ctx.exception.code, "UNSAFE_KEY_LOCATION")
            self.assertFalse((repo / "AGENTS.md").exists())
            self.assertFalse((repo / ".riglock").exists())
            self.assertFalse((repo / ".git" / "hooks" / "pre-commit").exists())
            self.assertFalse(unsafe_key.exists())

    def test_existing_invalid_key_and_external_evidence_fail_before_install(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "repo"
            repo.mkdir()
            subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
            invalid = base / "invalid.key"
            invalid.write_bytes(b"invalid-key")
            unsafe = base / "external" / ".project" / "03_EVIDENCE" / "hmac.key"
            for key, expected in ((invalid, "INVALID_HMAC_KEY"), (unsafe, "UNSAFE_KEY_LOCATION")):
                with self.subTest(code=expected), patch.dict(os.environ, {"RIGLOCK_HMAC_KEY_FILE": str(key)}):
                    with self.assertRaises(DispatchError) as ctx:
                        apply_configuration(host="generic", target_dir=repo, solved=solve_tiers([]))
                    self.assertEqual(ctx.exception.code, expected)
                    checks = run_doctor(repo_root=repo)["checks"]
                    self.assertEqual(next(c for c in checks if c["name"] == "hmac_key")["status"], "fail")
                    with self.assertRaises(git_gate.GateError):
                        git_gate.coordinator_hmac_key(repo, create=True)
                    self.assertFalse((repo / ".riglock").exists())
                    self.assertFalse((repo / "AGENTS.md").exists())
                    self.assertFalse((repo / ".git" / "hooks" / "pre-commit").exists())
            self.assertEqual(invalid.read_bytes(), b"invalid-key")
            self.assertFalse(unsafe.parent.exists())

    def test_manifest_json_valid_with_quotes_and_non_ascii_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "测试路径_non_ascii"
            solved = solve_tiers(["anthropic", "openai"])
            res = install_host_adapter(
                "generic",
                target,
                solved,
                bot_name='Bot "Quoted" \\ Name',
                user_language='English "Strict"',
            )
            manifest = Path(res["manifest_path"])
            self.assertTrue(manifest.is_file())
            parsed = json.loads(manifest.read_text(encoding="utf-8"))
            self.assertEqual(parsed["host"], "generic")
            self.assertEqual(parsed["bot_name"], 'Bot "Quoted" \\ Name')
            self.assertEqual(parsed["language_mandate"]["user_facing"], 'English "Strict"')

    def test_reconfigure_preserves_host_cost_profile_language_and_providers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_base:
            repo = Path(tmp_base) / "repo"
            repo.mkdir()
            subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
            key_file = Path(tmp_base) / "secrets" / "hmac.key"

            with patch.dict(os.environ, {"RIGLOCK_HMAC_KEY_FILE": str(key_file)}, clear=False):
                with contextlib.redirect_stdout(io.StringIO()):
                    rc = cli_main([
                        "init",
                        "--yes",
                        "--preset",
                        "dual",
                        "--host",
                        "cursor",
                        "--cost-profile",
                        "lean",
                        "--user-language",
                        "Chinese (zh-CN)",
                        "--target-dir",
                        str(repo),
                        "--json",
                    ])
                self.assertEqual(rc, 0)

                defaults = resolve_wizard_defaults(reconfigure=True, target_dir=str(repo))
                self.assertEqual(defaults["host"], "cursor")
                self.assertEqual(defaults["cost_profile"], "lean")
                self.assertEqual(defaults["user_language"], "Chinese (zh-CN)")
                self.assertEqual(len(defaults["providers"]), 2)

                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc2 = cli_main([
                        "reconfigure",
                        "--yes",
                        "--target-dir",
                        str(repo),
                        "--json",
                    ])
                self.assertEqual(rc2, 0)
                reconf_out = json.loads(buf.getvalue())
                self.assertEqual(reconf_out["host"], "cursor")
                self.assertEqual(reconf_out["solved"]["cost_profile"], "lean")
                self.assertEqual(reconf_out["user_language"], "Chinese (zh-CN)")

    def test_post_install_doctor_fail_propagates_nonzero_exit_code(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "ws"
            target.mkdir()
            failing_doctor = {
                "status": "fail",
                "spine_backend": "python",
                "checks": [{"name": "git", "status": "fail", "detail": "git missing"}],
                "fix_hints": ["Install Git"],
            }
            with patch("riglock.wizard.run_doctor", return_value=failing_doctor):
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = cli_main([
                        "init",
                        "--yes",
                        "--dry-run",
                        "--host",
                        "generic",
                        "--target-dir",
                        str(target),
                        "--json",
                    ])
                self.assertEqual(rc, 1)

    def test_node_cli_parity_theme_validation_utf8_and_doctor_exit(self) -> None:
        node_bin = shutil.which("node")
        dist_entry = REPO_ROOT / "dist" / "index.js"
        if not node_bin or not dist_entry.is_file():
            return

        # Invalid --theme must exit 2
        bad_theme = subprocess.run(
            [node_bin, str(REPO_ROOT / "bin" / "riglock.js"), "--theme", "bogus"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(bad_theme.returncode, 2)

        for args in (["doctor", "--bogus"], ["upgrade", "--host", "bogus"], ["demo", "--bogus"],
                     ["init", "--yes", "--bogus"], ["reconfigure", "--yes", "--bogus"]):
            with self.subTest(args=args):
                node = subprocess.run([node_bin, str(REPO_ROOT / "bin" / "riglock.js"), *args], cwd=REPO_ROOT,
                                      capture_output=True, encoding="utf-8", errors="replace")
                self.assertEqual(node.returncode, 2, node.stderr)
                self.assertEqual(node.stdout, "")
                if args[0] in ("doctor", "upgrade", "demo"):
                    python = subprocess.run([sys.executable, "-B", "-m", "riglock", *args], cwd=REPO_ROOT,
                                            capture_output=True, encoding="utf-8", errors="replace")
                    self.assertEqual(node.stderr, python.stderr)

        with tempfile.TemporaryDirectory() as tmp_base:
            non_ascii = Path(tmp_base) / "项目_utf8_repo"
            non_ascii.mkdir()
            subprocess.run(["git", "init"], cwd=str(non_ascii), check=True, capture_output=True)
            key_file = Path(tmp_base) / "secrets" / "hmac.key"
            env = {**os.environ, "RIGLOCK_HMAC_KEY_FILE": str(key_file)}

            init_proc = subprocess.run(
                [
                    node_bin,
                    str(REPO_ROOT / "bin" / "riglock.js"),
                    "init",
                    "--yes",
                    "--preset",
                    "dual",
                    "--host",
                    "generic",
                    "--cost-profile",
                    "lean",
                    "--user-language",
                    "Chinese (zh-CN)",
                    "--target-dir",
                    str(non_ascii),
                    "--no-color",
                ],
                cwd=str(REPO_ROOT),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            self.assertEqual(init_proc.returncode, 0, init_proc.stderr)
            self.assertTrue((non_ascii / ".riglock" / "manifest.json").is_file())

            # Node reconfigure preserves host, cost_profile, and language from Python defaults
            reconf_proc = subprocess.run(
                [
                    node_bin,
                    str(REPO_ROOT / "bin" / "riglock.js"),
                    "reconfigure",
                    "--yes",
                    "--dry-run",
                    "--target-dir",
                    str(non_ascii),
                    "--no-color",
                ],
                cwd=str(REPO_ROOT),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            self.assertEqual(reconf_proc.returncode, 0, reconf_proc.stderr)
            self.assertIn("Host: generic", reconf_proc.stdout)
            self.assertIn("Language: Chinese (zh-CN)", reconf_proc.stdout)
            self.assertIn("Cost: lean", reconf_proc.stdout)
            self.assertIn("[dry-run] No target configuration files modified", reconf_proc.stdout)

            # Doctor fail propagates non-zero exit through Node CLI
            bad_doc = subprocess.run(
                [
                    node_bin,
                    str(REPO_ROOT / "bin" / "riglock.js"),
                    "doctor",
                    "--repo",
                    str(non_ascii),
                    "--hmac-key-file",
                    str(non_ascii / "bad.key"),
                ],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(bad_doc.returncode, 1)

    def test_full_lifecycle_init_doctor_reconfigure_uninstall(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_base:
            repo = Path(tmp_base) / "repo"
            repo.mkdir()
            subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)

            key_file = Path(tmp_base) / "secrets" / "hmac.key"
            old_env = os.environ.get("RIGLOCK_HMAC_KEY_FILE")
            os.environ["RIGLOCK_HMAC_KEY_FILE"] = str(key_file)
            try:
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = cli_main([
                        "init",
                        "--yes",
                        "--preset",
                        "dual",
                        "--host",
                        "orca",
                        "--target-dir",
                        str(repo),
                        "--no-color",
                    ])
                self.assertEqual(rc, 0)
                self.assertTrue((repo / "SOUL.md").is_file())
                self.assertTrue((repo / "dept" / "CHARTER.md").is_file())
                self.assertTrue((repo / "dept" / "manifest.json").is_file())
                # Default --yes mode is hook-free (zero Git hooks touched).
                self.assertFalse((repo / ".git" / "hooks" / "pre-commit").exists())
                self.assertTrue(key_file.is_file())

                doc = run_doctor(repo_root=repo, manifest_path=repo / "dept" / "manifest.json", key_file=key_file)
                self.assertEqual(doc["status"], "ok", f"Doctor checks: {doc['checks']}")
                hook_chk = next(c for c in doc["checks"] if c["name"] == "git_hook")
                self.assertEqual(hook_chk["status"], "ok")
                self.assertIn("Hook-free mode", hook_chk["detail"])

                # Opt-in --with-hook installs the chained pre-commit hook.
                buf_hook = io.StringIO()
                with contextlib.redirect_stdout(buf_hook):
                    rc_hook = cli_main([
                        "init",
                        "--yes",
                        "--with-hook",
                        "--preset",
                        "dual",
                        "--host",
                        "orca",
                        "--target-dir",
                        str(repo),
                        "--no-color",
                    ])
                self.assertEqual(rc_hook, 0)
                self.assertTrue((repo / ".git" / "hooks" / "pre-commit").is_file())

                buf_reconf = io.StringIO()
                with contextlib.redirect_stdout(buf_reconf):
                    rc2 = cli_main([
                        "reconfigure",
                        "--yes",
                        "--preset",
                        "single",
                        "--host",
                        "orca",
                        "--target-dir",
                        str(repo),
                        "--no-color",
                    ])
                self.assertEqual(rc2, 0)
                manifest = json.loads((repo / "dept" / "manifest.json").read_text(encoding="utf-8"))
                self.assertEqual(manifest["solver_mode"], "single-vendor")

                uninst = run_uninstall(repo_root=repo, host="orca", target_root=repo)
                self.assertEqual(uninst["status"], "uninstalled")
                self.assertFalse((repo / "SOUL.md").exists())
                self.assertFalse((repo / ".git" / "hooks" / "pre-commit").exists())
            finally:
                if old_env is None:
                    os.environ.pop("RIGLOCK_HMAC_KEY_FILE", None)
                else:
                    os.environ["RIGLOCK_HMAC_KEY_FILE"] = old_env

    def test_riglock_check_alias_python_and_node(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            subprocess.run(["git", "init"], cwd=str(repo), capture_output=True, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo), check=True)
            subprocess.run(["git", "config", "user.email", "t@e.com"], cwd=str(repo), check=True)
            (repo / "clean.py").write_text("VALUE = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "clean.py"], cwd=str(repo), check=True)

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli_main(["check", "--repo", str(repo), "--format", "json"])
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["status"], "pass")

            # Also verify Node CLI `riglock check` if dist/index.js is built.
            bin_js = Path(__file__).resolve().parents[1] / "bin" / "riglock.js"
            dist_js = Path(__file__).resolve().parents[1] / "dist" / "index.js"
            if bin_js.is_file() and dist_js.is_file() and shutil.which("node"):
                proc = subprocess.run(
                    ["node", str(bin_js), "check", "--repo", str(repo), "--format", "json"],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                node_payload = json.loads(proc.stdout)
                self.assertEqual(node_payload["status"], "pass")

    def test_non_interactive_auto_update_status_matches_config_python_and_node(self) -> None:
        from riglock.updater import get_config, set_config

        node_bin = shutil.which("node")
        dist_entry = REPO_ROOT / "dist" / "index.js"
        for enabled, expected, forbidden in (
            (False, "Auto-update is OFF by default", "Auto-update is ON"),
            (True, "Auto-update is ON", "Auto-update is OFF"),
        ):
            with self.subTest(auto_update=enabled), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                target = root / "workspace"
                target.mkdir()
                riglock_home = root / "riglock_home"
                key_file = root / "hmac.key"
                env = {**os.environ, "RIGLOCK_HOME": str(riglock_home), "RIGLOCK_HMAC_KEY_FILE": str(key_file)}
                with patch.dict(os.environ, env):
                    if enabled:
                        set_config("auto_update", True)
                    buf = io.StringIO()
                    with contextlib.redirect_stdout(buf):
                        rc = cli_main([
                            "init", "--yes", "--preset", "gate-only", "--host", "generic",
                            "--target-dir", str(target), "--no-color",
                        ])
                    self.assertEqual(rc, 0)
                    self.assertIn(expected, buf.getvalue())
                    self.assertNotIn(forbidden, buf.getvalue())
                    self.assertIs(get_config()["auto_update"], enabled)

                    if not node_bin or not dist_entry.is_file():
                        self.skipTest("Node or compiled CLI is unavailable")
                    proc = subprocess.run(
                        [
                            node_bin, str(REPO_ROOT / "bin" / "riglock.js"), "init", "--yes",
                            "--preset", "gate-only", "--host", "generic",
                            "--target-dir", str(target), "--no-color",
                        ],
                        cwd=str(REPO_ROOT), env=env, capture_output=True,
                        encoding="utf-8", errors="replace", check=False,
                    )
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    self.assertIn(expected, proc.stdout)
                    self.assertNotIn(forbidden, proc.stdout)
                    self.assertIs(get_config()["auto_update"], enabled)

    def test_python_interactive_auto_update_persists_opt_in_and_opt_out(self) -> None:
        from riglock.updater import get_config, set_config

        for seed, choice, expected, expected_idx in (
            (False, "on", True, 1),
            (True, "off", False, 0),
        ):
            with self.subTest(seed=seed, choice=choice), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                target = root / "workspace"
                target.mkdir()
                env = {
                    "RIGLOCK_HOME": str(root / "riglock_home"),
                    "RIGLOCK_HMAC_KEY_FILE": str(root / "key"),
                    "CI": "",
                }
                defaults = resolve_wizard_defaults(target_dir=str(target), host="generic", preset="gate-only")
                defaults["env"]["tools"]["bitelock"]["available"] = True
                seen_default_idx: list[int] = []

                def fake_select(prompt: str, options: list[tuple[str, str]], index: int) -> tuple[str, bool]:
                    if "Automatic updates" in prompt:
                        seen_default_idx.append(index)
                        return (choice, False)
                    return (options[index][0], False)

                with (
                    contextlib.redirect_stdout(io.StringIO()) as out,
                    patch.dict(os.environ, env),
                    patch.object(sys.stdin, "isatty", return_value=True),
                    patch.object(out, "isatty", return_value=True),
                    patch("riglock.wizard.resolve_wizard_defaults", return_value=defaults),
                    patch("riglock.wizard.WizardUI.prompt_text", return_value=str(target)),
                    patch("riglock.wizard.WizardUI.select_one", side_effect=fake_select),
                    patch("riglock.wizard.WizardUI.select_multi", return_value=([], False)),
                    patch("riglock.wizard._confirm_optional", return_value=False),
                ):
                    if seed:
                        set_config("auto_update", True)
                    result = run_wizard(assume_yes=False, dry_run=False, install_hook=False)
                    self.assertEqual(result["status"], "ok")
                    self.assertEqual(seen_default_idx, [expected_idx])
                    self.assertIs(get_config()["auto_update"], expected)

    @staticmethod
    def _write_node_auto_update_loader(loader: Path) -> None:
        loader.write_text("""
const mock = `
export function intro() {}
export function note() {}
export function outro() {}
export function cancel() {}
export const isCancel = value => value === "__CANCEL__";
export const text = async options => options.initialValue;
export const select = async options => options.initialValue ?? options.options[0].value;
export const multiselect = async options => options.initialValues;
export const log = { info() {}, warn(msg) { console.error("WARN:" + String(msg)); }, success() {} };
export const spinner = () => ({start() {}, stop() {}});
export const confirm = async options => {
  if (String(options.message).includes("automatic updates")) {
    const expectedInit = process.env.EXPECTED_AUTO_UPDATE_INITIAL === "true";
    if (options.initialValue !== expectedInit) {
      throw Error("Expected auto_update initialValue=" + String(expectedInit) + ", got " + String(options.initialValue));
    }
    if (process.env.MOCK_AUTO_UPDATE === "cancel") return "__CANCEL__";
    return process.env.MOCK_AUTO_UPDATE === "true";
  }
  return false;
};
`;
export function resolve(name, context, next) {
  return name === "@clack/prompts" ? {url: "data:text/javascript," + encodeURIComponent(mock), shortCircuit: true}
    : next(name, context);
}
""", encoding="utf-8")

    def test_node_interactive_auto_update_persists_opt_in_and_opt_out(self) -> None:
        from riglock.updater import get_config, set_config

        node = shutil.which("node")
        entry = REPO_ROOT / "dist" / "wizard.js"
        if not node or not entry.is_file():
            self.skipTest("Node or compiled wizard is unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            loader = root / "mock-prompts.mjs"
            self._write_node_auto_update_loader(loader)
            script = """
const [entry, targetDir] = process.argv.slice(1);
process.stdin.isTTY = process.stdout.isTTY = true;
const {runNodeWizard} = await import(entry);
process.exitCode = await runNodeWizard({targetDir, host: 'generic', preset: 'gate-only',
  installHook: false, noColor: true, yes: false, dryRun: false});
"""
            for seed, choice, expected in ((False, "true", True), (True, "false", False)):
                with self.subTest(seed=seed, choice=choice):
                    target = root / f"ws_{choice}"
                    target.mkdir()
                    riglock_home = root / f"home_{choice}"
                    if seed:
                        with patch.dict(os.environ, {"RIGLOCK_HOME": str(riglock_home)}):
                            set_config("auto_update", True)
                    env = {
                        **os.environ,
                        "RIGLOCK_HOME": str(riglock_home),
                        "RIGLOCK_HMAC_KEY_FILE": str(root / "key"),
                        "CI": "",
                        "MOCK_AUTO_UPDATE": choice,
                        "EXPECTED_AUTO_UPDATE_INITIAL": "true" if seed else "false",
                    }
                    run = subprocess.run(
                        [node, "--experimental-loader", loader.as_uri(), "--input-type=module", "-e", script,
                         entry.as_uri(), str(target)],
                        env=env, cwd=REPO_ROOT, capture_output=True, timeout=30, encoding="utf-8",
                    )
                    self.assertEqual(run.returncode, 0, run.stderr)
                    with patch.dict(os.environ, {"RIGLOCK_HOME": str(riglock_home)}):
                        self.assertIs(get_config()["auto_update"], expected)

    def test_corrupted_update_state_falls_back_to_auto_update_off(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "workspace"
            target.mkdir()
            riglock_home = root / "riglock_home"
            riglock_home.mkdir()
            (riglock_home / "update_state.json").write_bytes(b"\xff\xfe\x00not-utf8")
            env = {
                **os.environ,
                "RIGLOCK_HOME": str(riglock_home),
                "RIGLOCK_HMAC_KEY_FILE": str(root / "key"),
            }
            with patch.dict(os.environ, env):
                defaults = resolve_wizard_defaults(target_dir=str(target), host="generic", preset="gate-only")
                self.assertIs(defaults["auto_update"], False)
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = cli_main([
                        "init", "--yes", "--preset", "gate-only", "--host", "generic",
                        "--target-dir", str(target), "--no-color",
                    ])
                self.assertEqual(rc, 0)
                self.assertIn("Auto-update is OFF by default", buf.getvalue())
                self.assertNotIn("Auto-update is ON", buf.getvalue())

    def test_python_interactive_auto_update_escape_preserves_existing_preference(self) -> None:
        from riglock.updater import get_config, set_config

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "workspace"
            target.mkdir()
            env = {
                "RIGLOCK_HOME": str(root / "riglock_home"),
                "RIGLOCK_HMAC_KEY_FILE": str(root / "key"),
                "CI": "",
            }
            defaults = resolve_wizard_defaults(target_dir=str(target), host="generic", preset="gate-only")
            defaults["env"]["tools"]["bitelock"]["available"] = True

            def fake_select(prompt: str, options: list[tuple[str, str]], index: int) -> tuple[str, bool]:
                if "Automatic updates" in prompt:
                    return ("off", True)
                return (options[index][0], False)

            with (
                contextlib.redirect_stdout(io.StringIO()) as out,
                patch.dict(os.environ, env),
                patch.object(sys.stdin, "isatty", return_value=True),
                patch.object(out, "isatty", return_value=True),
                patch("riglock.wizard.resolve_wizard_defaults", return_value=defaults),
                patch("riglock.wizard.WizardUI.prompt_text", return_value=str(target)),
                patch("riglock.wizard.WizardUI.select_one", side_effect=fake_select),
                patch("riglock.wizard.WizardUI.select_multi", return_value=([], False)),
                patch("riglock.wizard._confirm_optional", return_value=False),
            ):
                set_config("auto_update", True)
                result = run_wizard(assume_yes=False, dry_run=False, install_hook=False)
                self.assertEqual(result["status"], "ok")
                self.assertIs(get_config()["auto_update"], True)

    def test_python_save_failure_warns_and_config_set_exits_one(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "workspace"
            target.mkdir()
            env = {"RIGLOCK_HOME": str(root / "riglock_home"), "RIGLOCK_HMAC_KEY_FILE": str(root / "key"), "CI": ""}
            defaults = resolve_wizard_defaults(target_dir=str(target), host="generic", preset="gate-only")
            defaults["env"]["tools"]["bitelock"]["available"] = True

            def fake_select(prompt: str, options: list[tuple[str, str]], index: int) -> tuple[str, bool]:
                return ("on", False) if "Automatic updates" in prompt else (options[index][0], False)

            with (
                contextlib.redirect_stdout(io.StringIO()) as out,
                patch.dict(os.environ, env),
                patch.object(sys.stdin, "isatty", return_value=True),
                patch.object(out, "isatty", return_value=True),
                patch("riglock.wizard.resolve_wizard_defaults", return_value=defaults),
                patch("riglock.wizard.WizardUI.prompt_text", return_value=str(target)),
                patch("riglock.wizard.WizardUI.select_one", side_effect=fake_select),
                patch("riglock.wizard.WizardUI.select_multi", return_value=([], False)),
                patch("riglock.wizard._confirm_optional", return_value=False),
                patch("riglock.updater.set_config", side_effect=OSError("read-only")),
            ):
                result = run_wizard(assume_yes=False, dry_run=False, install_hook=False)
            self.assertEqual(result["status"], "ok")
            self.assertIn("Could not save auto_update=true", out.getvalue())
            self.assertIn("riglock config set auto_update true", out.getvalue())

            cli_out, cli_err = io.StringIO(), io.StringIO()
            with (
                patch.dict(os.environ, env),
                patch("riglock.updater.set_config", side_effect=OSError("disk full")),
                contextlib.redirect_stdout(cli_out),
                contextlib.redirect_stderr(cli_err),
            ):
                rc = cli_main(["config", "set", "auto_update", "true"])
            self.assertEqual(rc, 1)
            self.assertEqual(cli_out.getvalue(), "")
            self.assertIn("Failed to save config 'auto_update'", cli_err.getvalue())

    def test_node_interactive_auto_update_cancel_and_save_failure(self) -> None:
        from riglock.updater import get_config, set_config

        node = shutil.which("node")
        entry = REPO_ROOT / "dist" / "wizard.js"
        if not node or not entry.is_file():
            self.skipTest("Node or compiled wizard is unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            loader = root / "mock-prompts.mjs"
            self._write_node_auto_update_loader(loader)
            script = (
                "const [entry, targetDir] = process.argv.slice(1);"
                "process.stdin.isTTY = process.stdout.isTTY = true;"
                "const {runNodeWizard} = await import(entry);"
                "process.exitCode = await runNodeWizard({targetDir, host: 'generic', preset: 'gate-only',"
                " installHook: false, noColor: true, yes: false, dryRun: false});"
            )
            # 1. Cancel leaves pre-seeded auto_update=True untouched.
            cancel_home = root / "home_cancel"
            with patch.dict(os.environ, {"RIGLOCK_HOME": str(cancel_home)}):
                set_config("auto_update", True)
            cancel_target = root / "ws_cancel"
            cancel_target.mkdir()
            env_cancel = {
                **os.environ, "RIGLOCK_HOME": str(cancel_home), "RIGLOCK_HMAC_KEY_FILE": str(root / "key"),
                "CI": "", "MOCK_AUTO_UPDATE": "cancel", "EXPECTED_AUTO_UPDATE_INITIAL": "true",
            }
            res_cancel = subprocess.run(
                [node, "--experimental-loader", loader.as_uri(), "--input-type=module", "-e", script,
                 entry.as_uri(), str(cancel_target)],
                env=env_cancel, cwd=REPO_ROOT, capture_output=True, timeout=30, encoding="utf-8",
            )
            self.assertEqual(res_cancel.returncode, 0, res_cancel.stderr)
            with patch.dict(os.environ, {"RIGLOCK_HOME": str(cancel_home)}):
                self.assertIs(get_config()["auto_update"], True)

            # 2. Unwritable RIGLOCK_HOME (regular file) warns cleanly instead of crashing.
            blocked_home = root / "blocked_home_file"
            blocked_home.write_text("not a dir", encoding="utf-8")
            fail_target = root / "ws_fail"
            fail_target.mkdir()
            env_fail = {
                **os.environ, "RIGLOCK_HOME": str(blocked_home), "RIGLOCK_HMAC_KEY_FILE": str(root / "key"),
                "CI": "", "MOCK_AUTO_UPDATE": "true", "EXPECTED_AUTO_UPDATE_INITIAL": "false",
            }
            res_fail = subprocess.run(
                [node, "--experimental-loader", loader.as_uri(), "--input-type=module", "-e", script,
                 entry.as_uri(), str(fail_target)],
                env=env_fail, cwd=REPO_ROOT, capture_output=True, timeout=30, encoding="utf-8",
            )
            self.assertEqual(res_fail.returncode, 0, res_fail.stderr)
            self.assertIn("WARN:Could not save auto_update=true", res_fail.stderr)
            self.assertIn("riglock config set auto_update true", res_fail.stderr)

    def _seed_dna_git_repo(self, repo: Path) -> Path:
        repo.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "RigLock Test"], cwd=str(repo), check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@riglock.invalid"], cwd=str(repo), check=True, capture_output=True)
        (repo / "pyproject.toml").write_text("[project]\nname = 'demo'\n", encoding="utf-8", newline="\n")
        (repo / "pkg" / "harnesses").mkdir(parents=True, exist_ok=True)
        (repo / "pkg" / "harnesses" / "runner.py").write_text("import os\n", encoding="utf-8", newline="\n")
        (repo / "pkg" / "tasks").mkdir(parents=True, exist_ok=True)
        (repo / "pkg" / "tasks" / "core.py").write_text("import json\n", encoding="utf-8", newline="\n")
        subprocess.run(["git", "add", "."], cwd=str(repo), check=True, capture_output=True)
        subprocess.run(
            ["git", "commit", "--no-gpg-sign", "-m", "feat: seed layered python repo"],
            cwd=str(repo), check=True, capture_output=True,
        )
        return repo

    def test_node_init_generates_project_dna_boundaries_matching_json_init(self) -> None:
        node = shutil.which("node")
        dist_entry = REPO_ROOT / "dist" / "index.js"
        if not node or not dist_entry.is_file():
            self.skipTest("Node or dist/index.js is unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo_node = self._seed_dna_git_repo(root / "repo_node")
            repo_json = self._seed_dna_git_repo(root / "repo_json")
            env = {**os.environ, "RIGLOCK_HMAC_KEY_FILE": str(root / "secrets" / "hmac.key")}
            cli = [node, str(REPO_ROOT / "bin" / "riglock.js")]

            res_node = subprocess.run(
                [*cli, "init", "--yes", "--host", "generic", "--target-dir", str(repo_node), "--no-color"],
                cwd=str(REPO_ROOT), env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
            )
            self.assertEqual(res_node.returncode, 0, res_node.stderr)

            res_json = subprocess.run(
                [*cli, "init", "--yes", "--host", "generic", "--target-dir", str(repo_json), "--json"],
                cwd=str(REPO_ROOT), env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
            )
            self.assertEqual(res_json.returncode, 0, res_json.stderr)

            node_boundaries = repo_node / ".riglock" / "architecture_boundaries.json"
            json_boundaries = repo_json / ".riglock" / "architecture_boundaries.json"
            self.assertTrue(node_boundaries.is_file(), "Node init must generate .riglock/architecture_boundaries.json")
            self.assertTrue(json_boundaries.is_file())

            node_payload = json.loads(node_boundaries.read_text(encoding="utf-8"))
            json_payload = json.loads(json_boundaries.read_text(encoding="utf-8"))
            self.assertEqual(node_payload, json_payload)
            rule_ids = {r["rule_id"] for r in node_payload["architecture_boundaries"]}
            self.assertIn("PKG_HARNESS_NO_UPWARD_IMPORT", rule_ids)
            self.assertIn("PKG_TASKS_NO_PRESENTATION_IMPORT", rule_ids)

    def test_node_init_dry_run_writes_no_project_dna_and_reconfigure_preserves_custom_boundaries(self) -> None:
        node = shutil.which("node")
        dist_entry = REPO_ROOT / "dist" / "index.js"
        if not node or not dist_entry.is_file():
            self.skipTest("Node or dist/index.js is unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = {**os.environ, "RIGLOCK_HMAC_KEY_FILE": str(root / "secrets" / "hmac.key")}
            cli = [node, str(REPO_ROOT / "bin" / "riglock.js")]

            repo_dry = self._seed_dna_git_repo(root / "repo_dry")
            res_dry = subprocess.run(
                [*cli, "init", "--yes", "--dry-run", "--host", "generic", "--target-dir", str(repo_dry), "--no-color"],
                cwd=str(REPO_ROOT), env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
            )
            self.assertEqual(res_dry.returncode, 0, res_dry.stderr)
            self.assertFalse((repo_dry / ".riglock").exists())
            self.assertFalse((repo_dry / "AGENTS.md").exists())

            repo_reconf = self._seed_dna_git_repo(root / "repo_reconf")
            custom_boundaries = repo_reconf / ".riglock" / "architecture_boundaries.json"
            custom_boundaries.parent.mkdir(parents=True, exist_ok=True)
            custom_text = json.dumps({
                "schema": "riglock-architecture-boundaries-v1",
                "architecture_boundaries": [{
                    "rule_id": "CUSTOM_USER_RULE",
                    "from_glob": "pkg/*.py",
                    "forbid_imports": ["pkg.forbidden"],
                    "fix_hint": "Keep custom user rule intact.",
                }],
            }, indent=2) + "\n"
            custom_boundaries.write_text(custom_text, encoding="utf-8", newline="\n")

            res_reconf = subprocess.run(
                [*cli, "reconfigure", "--yes", "--host", "generic", "--target-dir", str(repo_reconf), "--no-color"],
                cwd=str(REPO_ROOT), env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
            )
            self.assertEqual(res_reconf.returncode, 0, res_reconf.stderr)
            self.assertEqual(custom_boundaries.read_bytes(), custom_text.encode("utf-8"))

    def test_node_init_non_git_orca_skips_project_dna_boundaries(self) -> None:
        node = shutil.which("node")
        dist_entry = REPO_ROOT / "dist" / "index.js"
        if not node or not dist_entry.is_file():
            self.skipTest("Node or dist/index.js is unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bot_home = root / "orca_bot_home"
            bot_home.mkdir()
            env = {**os.environ, "RIGLOCK_HMAC_KEY_FILE": str(root / "secrets" / "hmac.key")}
            cli = [node, str(REPO_ROOT / "bin" / "riglock.js")]

            res = subprocess.run(
                [*cli, "init", "--yes", "--host", "orca", "--target-dir", str(bot_home), "--no-color"],
                cwd=str(REPO_ROOT), env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertTrue((bot_home / "dept" / "manifest.json").is_file())
            self.assertFalse((bot_home / ".riglock" / "architecture_boundaries.json").exists())

    def test_node_init_git_orca_repo_generates_project_dna_boundaries(self) -> None:
        node = shutil.which("node")
        dist_entry = REPO_ROOT / "dist" / "index.js"
        if not node or not dist_entry.is_file():
            self.skipTest("Node or dist/index.js is unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            orca_repo = self._seed_dna_git_repo(root / "orca_git_repo")
            env = {**os.environ, "RIGLOCK_HMAC_KEY_FILE": str(root / "secrets" / "hmac.key")}
            cli = [node, str(REPO_ROOT / "bin" / "riglock.js")]

            res = subprocess.run(
                [*cli, "init", "--yes", "--host", "orca", "--target-dir", str(orca_repo), "--no-color"],
                cwd=str(REPO_ROOT), env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertTrue((orca_repo / "dept" / "manifest.json").is_file())
            boundaries = orca_repo / ".riglock" / "architecture_boundaries.json"
            self.assertTrue(boundaries.is_file())
            payload = json.loads(boundaries.read_text(encoding="utf-8"))
            rule_ids = {r["rule_id"] for r in payload["architecture_boundaries"]}
            self.assertIn("PKG_HARNESS_NO_UPWARD_IMPORT", rule_ids)
            self.assertIn("PKG_TASKS_NO_PRESENTATION_IMPORT", rule_ids)

    def test_apply_json_stdout_includes_dna_payload_and_skips_on_reconfigure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = self._seed_dna_git_repo(root / "apply_repo")
            env = {"RIGLOCK_HMAC_KEY_FILE": str(root / "secrets" / "hmac.key")}
            with patch.dict(os.environ, env, clear=False):
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = cli_main(["apply", "--host", "generic", "--target-dir", str(repo), "--no-hook"])
                self.assertEqual(rc, 0)
                applied = json.loads(buf.getvalue())
                self.assertIn("dna", applied)
                dna = applied["dna"]
                self.assertEqual(dna["schema"], "riglock-project-dna-v1")
                self.assertTrue(dna["boundaries_written"])
                if "status" in dna:
                    self.assertIn(dna["status"], ("ok", "skipped", "error"))

                reconf_buf = io.StringIO()
                with contextlib.redirect_stdout(reconf_buf):
                    rc_reconf = cli_main([
                        "apply", "--host", "generic", "--target-dir", str(repo), "--no-hook", "--reconfigure",
                    ])
                self.assertEqual(rc_reconf, 0)
                reconf_applied = json.loads(reconf_buf.getvalue())
                self.assertNotIn("dna", reconf_applied)

    def test_node_init_git_monorepo_subdir_generates_project_dna_boundaries(self) -> None:
        node = shutil.which("node")
        dist_entry = REPO_ROOT / "dist" / "index.js"
        if not node or not dist_entry.is_file():
            self.skipTest("Node or dist/index.js is unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = self._seed_dna_git_repo(root / "monorepo")
            subdir = repo / "packages" / "app"
            (subdir / "pkg" / "harnesses").mkdir(parents=True, exist_ok=True)
            (subdir / "pkg" / "harnesses" / "runner.py").write_text("import os\n", encoding="utf-8", newline="\n")
            (subdir / "pkg" / "tasks").mkdir(parents=True, exist_ok=True)
            (subdir / "pkg" / "tasks" / "core.py").write_text("import json\n", encoding="utf-8", newline="\n")
            subprocess.run(["git", "add", "."], cwd=str(repo), check=True, capture_output=True)
            subprocess.run(
                ["git", "commit", "--no-gpg-sign", "-m", "feat: add monorepo subdir package"],
                cwd=str(repo), check=True, capture_output=True,
            )
            env = {**os.environ, "RIGLOCK_HMAC_KEY_FILE": str(root / "secrets" / "hmac.key")}
            cli = [node, str(REPO_ROOT / "bin" / "riglock.js")]

            res = subprocess.run(
                [*cli, "init", "--yes", "--host", "generic", "--target-dir", str(subdir), "--no-color"],
                cwd=str(REPO_ROOT), env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            boundaries = subdir / ".riglock" / "architecture_boundaries.json"
            self.assertTrue(boundaries.is_file())
            payload = json.loads(boundaries.read_text(encoding="utf-8"))
            rule_ids = {r["rule_id"] for r in payload["architecture_boundaries"]}
            self.assertIn("PKG_HARNESS_NO_UPWARD_IMPORT", rule_ids)
            self.assertIn("PKG_TASKS_NO_PRESENTATION_IMPORT", rule_ids)


if __name__ == "__main__":
    unittest.main()
