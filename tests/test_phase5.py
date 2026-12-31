"""Tests for Phase 5: bootstrap, 4-tool stdio MCP server, calibrate, demo, Node CLI forwarding."""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from riglock.harnesses import git_gate
from riglock.stats import collect_stats, render_terminal
from riglock.tasks import ledger
from riglock.tasks.bootstrap import bootstrap_repo
from riglock.tasks.calibrate import calibrate_from_ledger
from riglock.tasks.demo import run_offline_demo
from riglock.tasks.mcp_server import RigLockMCPServer, serve_stdio
from riglock.tasks.proof import run_red_to_green_proof

REPO_ROOT = Path(__file__).resolve().parent.parent


def _git(cwd: Path, *args: str) -> None:
    proc = subprocess.run(
        ["git", "-c", "commit.gpgsign=false", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {(proc.stderr or proc.stdout).strip()}")


def _init_sample_repo(base: Path) -> Path:
    repo = base / "repo"
    (repo / "src").mkdir(parents=True, exist_ok=True)
    (repo / "tests").mkdir(parents=True, exist_ok=True)
    (repo / ".project").mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")

    (repo / "src" / "core.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
    (repo / "src" / "a.py").write_text("from src.core import add\n\ndef f():\n    return add(1, 2)\n", encoding="utf-8")
    (repo / "src" / "b.py").write_text("from src.core import add\n\ndef g():\n    return add(3, 4)\n", encoding="utf-8")
    (repo / "tests" / "test_core.py").write_text(
        "import unittest\nfrom src.core import add\n\nclass T(unittest.TestCase):\n    def test_add(self):\n        self.assertEqual(add(1, 2), 3)\n",
        encoding="utf-8",
    )
    (repo / ".project" / "VERIFY_COMMANDS.json").write_text(
        json.dumps({"fast": [f"{sys.executable} -B -m unittest discover -s tests"]}),
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "--no-gpg-sign", "-m", "chore: initial commit")

    # Add churn + revert commit touching src/core.py
    (repo / "src" / "core.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n\ndef sub(a: int, b: int) -> int:\n    return a - b\n",
        encoding="utf-8",
    )
    _git(repo, "add", "src/core.py")
    _git(repo, "commit", "--no-gpg-sign", "-m", "revert: rollback core change")
    return repo


class TestPhase5Bootstrap(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="riglock_p5_boot_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_bootstrap_generates_and_preserves(self) -> None:
        repo = _init_sample_repo(self.tmp)
        res = bootstrap_repo(repo)
        self.assertEqual(res["status"], "ok")
        self.assertIn(".riglock/baseline.json", res["generated"])
        self.assertIn(".project/FEATURE_MAP.json", res["generated"])
        self.assertTrue((repo / ".riglock" / "baseline.json").is_file())
        fmap_path = repo / ".project" / "FEATURE_MAP.json"
        self.assertTrue(fmap_path.is_file())

        # src/core.py should be top hotspot (highest churn, revert, and fan_in)
        self.assertTrue(res["hotspots"])
        self.assertEqual(res["hotspots"][0]["path"], "src/core.py")

        # Existing config is preserved without --force
        sentinel = json.dumps({"version": 1, "features": {"custom": {"owned_files": ["src/core.py"], "entrypoints": []}}})
        fmap_path.write_text(sentinel, encoding="utf-8")
        res2 = bootstrap_repo(repo, force=False)
        self.assertIn(".project/FEATURE_MAP.json", res2["preserved"])
        self.assertIn(".riglock/baseline.json", res2["preserved"])
        self.assertEqual(fmap_path.read_text(encoding="utf-8"), sentinel)

        # --force overwrites cleanly
        res3 = bootstrap_repo(repo, force=True)
        self.assertIn(".project/FEATURE_MAP.json", res3["generated"])
        self.assertIn(".riglock/baseline.json", res3["generated"])

    def test_bootstrap_cli_json(self) -> None:
        repo = _init_sample_repo(self.tmp)
        proc = subprocess.run(
            [sys.executable, "-B", "-m", "riglock", "bootstrap", "--repo", str(repo), "--json"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(data["status"], "ok")
        self.assertIn(".riglock/baseline.json", data["generated"])

    def test_bootstrap_invalid_repo_returns_structured_error(self) -> None:
        missing = self.tmp / "does_not_exist"
        file_path = self.tmp / "not_a_dir.txt"
        file_path.write_text("hello\n", encoding="utf-8")

        for bad_target in (missing, file_path):
            with self.subTest(target=bad_target.name):
                proc = subprocess.run(
                    [sys.executable, "-B", "-m", "riglock", "bootstrap", "--repo", str(bad_target), "--json"],
                    cwd=str(REPO_ROOT),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    check=False,
                )
                self.assertEqual(proc.returncode, 1, proc.stderr)
                self.assertEqual(proc.stderr.strip(), "")
                payload = json.loads(proc.stdout)
                self.assertEqual(payload["status"], "fail")
                self.assertEqual(payload["code"], "INVALID_REPO")
        self.assertFalse(missing.exists())


class TestPhase5MCPServer(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="riglock_p5_mcp_"))
        self.repo = _init_sample_repo(self.tmp)
        self.state_root = self.tmp / "state"
        self.key_file = self.tmp / "secrets" / "hmac.key"
        self._old_wt_env = os.environ.get("RIGLOCK_WORKTREE_ROOT")
        self._old_wt_attr = git_gate.WORKTREE_ROOT
        wt_root = self.tmp / "worktrees"
        os.environ["RIGLOCK_WORKTREE_ROOT"] = str(wt_root)
        git_gate.WORKTREE_ROOT = wt_root

    def tearDown(self) -> None:
        git_gate.WORKTREE_ROOT = self._old_wt_attr
        if self._old_wt_env is None:
            os.environ.pop("RIGLOCK_WORKTREE_ROOT", None)
        else:
            os.environ["RIGLOCK_WORKTREE_ROOT"] = self._old_wt_env
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_mcp_protocol_and_all_four_tools(self) -> None:
        server = RigLockMCPServer(
            self.repo,
            state_root=self.state_root,
            hmac_key_file=self.key_file,
        )

        # initialize
        init_resp = server.handle_request({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "test"}},
        })
        self.assertIsNotNone(init_resp)
        assert init_resp is not None
        self.assertEqual(init_resp["result"]["serverInfo"]["name"], "riglock")

        # notifications/initialized returns None
        self.assertIsNone(server.handle_request({"jsonrpc": "2.0", "method": "notifications/initialized"}))

        # tools/list returns the 4 core tools + 4 Stage 3 tools
        list_resp = server.handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        assert list_resp is not None
        tool_names = [t["name"] for t in list_resp["result"]["tools"]]
        self.assertEqual(
            tool_names,
            [
                "acquire_scope",
                "get_sliced_context",
                "verify_change",
                "record_invariant",
                "riglock_register_host",
                "riglock_set_tier",
                "riglock_claim_scope",
                "riglock_land_check",
            ],
        )

        # 1. acquire_scope
        acq = server.handle_request({
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "acquire_scope",
                "arguments": {
                    "task_id": "mcp-t1",
                    "paths": ["src/core.py"],
                    "risk": "fast",
                    "provider": "openai",
                    "author_dispatch_id": "d-author",
                    "offline": True,
                },
            },
        })
        assert acq is not None
        self.assertFalse(acq["result"]["isError"], acq["result"]["content"][0]["text"])
        acq_data = json.loads(acq["result"]["content"][0]["text"])
        worktree = Path(acq_data["worktree"])
        self.assertTrue(worktree.is_dir())

        # 2. get_sliced_context
        ctx = server.handle_request({
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {
                "name": "get_sliced_context",
                "arguments": {"task_id": "mcp-t1", "goal": "Add helper function", "max_tokens": 2000},
            },
        })
        assert ctx is not None
        self.assertFalse(ctx["result"]["isError"])
        ctx_data = json.loads(ctx["result"]["content"][0]["text"])
        self.assertIn("Part 1:", ctx_data["prompt"])
        self.assertLessEqual(ctx_data["estimated_tokens"], 2000)

        # 3. record_invariant (valid + invalid self-verify)
        inv_ok = server.handle_request({
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {
                "name": "record_invariant",
                "arguments": {
                    "id": "no-eval",
                    "description": "Disallow eval() calls in src/",
                    "rule_type": "forbidden_call",
                    "pattern": "eval",
                    "path_globs": ["src/**/*.py"],
                    "red_example": "x = eval('1+1')\n",
                    "green_example": "x = 1 + 1\n",
                },
            },
        })
        assert inv_ok is not None
        self.assertFalse(inv_ok["result"]["isError"])
        self.assertTrue((self.repo / ".riglock" / "invariants" / "no-eval.json").is_file())

        inv_bad = server.handle_request({
            "jsonrpc": "2.0",
            "id": 6,
            "method": "tools/call",
            "params": {
                "name": "record_invariant",
                "arguments": {
                    "id": "bad-inv",
                    "description": "Bad rule",
                    "rule_type": "forbidden_call",
                    "pattern": "eval",
                    "path_globs": ["src/**/*.py"],
                    "red_example": "x = 1\n",
                    "green_example": "x = 2\n",
                },
            },
        })
        assert inv_bad is not None
        self.assertTrue(inv_bad["result"]["isError"])

        # 4. verify_change
        (worktree / "src" / "core.py").write_text(
            "def add(a: int, b: int) -> int:\n    return a + b\n\ndef mul(a: int, b: int) -> int:\n    return a * b\n",
            encoding="utf-8",
        )
        _git(worktree, "add", "src/core.py")
        _git(worktree, "commit", "-m", "feat: add mul")

        ver = server.handle_request({
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {"name": "verify_change", "arguments": {"task_id": "mcp-t1", "timeout": 60}},
        })
        assert ver is not None
        self.assertFalse(ver["result"]["isError"], ver["result"]["content"][0]["text"])
        ver_data = json.loads(ver["result"]["content"][0]["text"])
        self.assertEqual(ver_data["gate"]["status"], "ok")
        self.assertEqual(ver_data["proof"]["schema"], "riglock-proof-v1")

        # Unknown tool / method errors
        unk_tool = server.handle_request({
            "jsonrpc": "2.0",
            "id": 8,
            "method": "tools/call",
            "params": {"name": "nonexistent", "arguments": {}},
        })
        assert unk_tool is not None
        self.assertEqual(unk_tool["error"]["code"], -32601)
        unk_method = server.handle_request({"jsonrpc": "2.0", "id": 9, "method": "foo/bar"})
        assert unk_method is not None
        self.assertEqual(unk_method["error"]["code"], -32601)

    def test_serve_stdio_handles_parse_error_and_clean_stdout(self) -> None:
        in_buf = io.StringIO(
            '{"jsonrpc":"2.0","id":1,"method":"tools/list"}\n'
            'not-json\n'
        )
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        rc = serve_stdio(
            self.repo,
            stdin=in_buf,
            stdout=out_buf,
            stderr=err_buf,
            state_root=self.state_root,
            hmac_key_file=self.key_file,
        )
        self.assertEqual(rc, 0)
        lines = [ln for ln in out_buf.getvalue().splitlines() if ln.strip()]
        self.assertEqual(len(lines), 2)
        first = json.loads(lines[0])
        second = json.loads(lines[1])
        self.assertEqual(len(first["result"]["tools"]), 8)
        self.assertEqual(second["error"]["code"], -32700)
        self.assertIn("parse error", err_buf.getvalue().lower())

    def _prepare_mcp_task_with_mul(self, task_id: str) -> RigLockMCPServer:
        server = RigLockMCPServer(
            self.repo,
            state_root=self.state_root,
            hmac_key_file=self.key_file,
        )
        acq = server.handle_request({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "acquire_scope",
                "arguments": {
                    "task_id": task_id,
                    "paths": ["src/core.py"],
                    "risk": "fast",
                    "provider": "openai",
                    "author_dispatch_id": "d-author",
                    "offline": True,
                },
            },
        })
        assert acq is not None
        self.assertFalse(acq["result"]["isError"], acq["result"]["content"][0]["text"])
        worktree = Path(json.loads(acq["result"]["content"][0]["text"])["worktree"])
        (worktree / "src" / "core.py").write_text(
            "def add(a: int, b: int) -> int:\n    return a + b\n\ndef mul(a: int, b: int) -> int:\n    return a * b\n",
            encoding="utf-8",
        )
        _git(worktree, "add", "src/core.py")
        _git(worktree, "commit", "--no-gpg-sign", "-m", "feat: add mul")
        return server

    def test_verify_change_fails_closed_when_regression_proof_fails_on_head(self) -> None:
        server = self._prepare_mcp_task_with_mul("mcp-proof-fail")
        test_cmd = f'"{sys.executable}" -B -c "from src.core import mul; assert mul(2, 3) == 999"'
        ver = server.handle_request({
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "verify_change",
                "arguments": {"task_id": "mcp-proof-fail", "test_cmd": test_cmd, "timeout": 60},
            },
        })
        assert ver is not None
        ver_data = json.loads(ver["result"]["content"][0]["text"])
        self.assertTrue(ver["result"]["isError"], ver_data)
        self.assertEqual(ver_data["status"], "fail")
        self.assertEqual(ver_data["gate"]["status"], "ok")
        self.assertEqual(ver_data["proof"]["schema"], "riglock-proof-v1")
        r2g = ver_data["proof"]["red_to_green"]
        self.assertFalse(r2g["verified"])
        self.assertNotEqual(r2g["head_exit_code"], 0)
        self.assertEqual(ver_data["proof_error"], r2g["reason"])

    def test_verify_change_succeeds_when_regression_proof_passes(self) -> None:
        server = self._prepare_mcp_task_with_mul("mcp-proof-pass")
        test_cmd = f'"{sys.executable}" -B -c "from src.core import mul; assert mul(2, 3) == 6"'
        ver = server.handle_request({
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "verify_change",
                "arguments": {"task_id": "mcp-proof-pass", "test_cmd": test_cmd, "timeout": 60},
            },
        })
        assert ver is not None
        ver_data = json.loads(ver["result"]["content"][0]["text"])
        self.assertFalse(ver["result"]["isError"], ver_data)
        self.assertEqual(ver_data["status"], "ok")
        self.assertEqual(ver_data["gate"]["status"], "ok")
        r2g = ver_data["proof"]["red_to_green"]
        self.assertTrue(r2g["verified"])
        self.assertEqual(r2g["head_exit_code"], 0)
        self.assertNotIn("proof_error", ver_data)

    def test_verify_change_succeeds_without_regression_proof(self) -> None:
        server = self._prepare_mcp_task_with_mul("mcp-no-proof")
        ver = server.handle_request({
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "verify_change",
                "arguments": {"task_id": "mcp-no-proof", "timeout": 60},
            },
        })
        assert ver is not None
        ver_data = json.loads(ver["result"]["content"][0]["text"])
        self.assertFalse(ver["result"]["isError"], ver_data)
        self.assertEqual(ver_data["status"], "ok")
        self.assertEqual(ver_data["gate"]["status"], "ok")
        self.assertEqual(ver_data["proof"]["schema"], "riglock-proof-v1")
        self.assertFalse(ver_data["proof"]["red_to_green"]["verified"])
        self.assertNotIn("proof_error", ver_data)

    def test_verify_change_rejects_malformed_test_cmd(self) -> None:
        server = RigLockMCPServer(
            self.repo,
            state_root=self.state_root,
            hmac_key_file=self.key_file,
        )
        for bad_cmd in (None, False, 123, "", "   "):
            ver = server.handle_request({
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "verify_change",
                    "arguments": {"task_id": "mcp-bad-cmd", "test_cmd": bad_cmd},
                },
            })
            assert ver is not None
            ver_data = json.loads(ver["result"]["content"][0]["text"])
            self.assertTrue(ver["result"]["isError"], (bad_cmd, ver_data))
            self.assertEqual(ver_data["status"], "fail")
            self.assertEqual(ver_data["code"], "INVALID_TEST_CMD")
            self.assertTrue(ver_data["error"])

    def test_verify_change_populates_proof_error_on_empty_exception(self) -> None:
        server = self._prepare_mcp_task_with_mul("mcp-empty-exc")
        with mock.patch("riglock.tasks.mcp_server.proof_mod.prove_task", side_effect=RuntimeError()):
            ver = server.handle_request({
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "verify_change",
                    "arguments": {"task_id": "mcp-empty-exc", "timeout": 60},
                },
            })
        assert ver is not None
        ver_data = json.loads(ver["result"]["content"][0]["text"])
        self.assertTrue(ver["result"]["isError"], ver_data)
        self.assertEqual(ver_data["status"], "fail")
        self.assertEqual(ver_data["gate"]["status"], "ok")
        self.assertIsNone(ver_data["proof"])
        self.assertEqual(ver_data["proof_error"], "RuntimeError")

    def test_red_to_green_rejects_base_infra_exit_codes(self) -> None:
        for infra_rc in (124, 127):
            with mock.patch(
                "riglock.tasks.proof._run_test_cmd",
                side_effect=[(infra_rc, "infra error"), (0, "ok")],
            ):
                r2g = run_red_to_green_proof(self.repo, "HEAD~1", "HEAD", "pytest")
            self.assertFalse(r2g["verified"], (infra_rc, r2g))
            self.assertEqual(r2g["base_exit_code"], infra_rc)
            self.assertEqual(r2g["head_exit_code"], 0)
            self.assertIn("infrastructure failure", r2g["reason"])

    def test_verify_change_fails_closed_on_base_infra_exit_codes(self) -> None:
        server = self._prepare_mcp_task_with_mul("mcp-infra-proof")
        test_cmd = f'"{sys.executable}" -B -c "pass"'
        for infra_rc in (124, 127):
            with mock.patch(
                "riglock.tasks.proof._run_test_cmd",
                side_effect=[(infra_rc, "infra error"), (0, "ok")],
            ):
                ver = server.handle_request({
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "verify_change",
                        "arguments": {"task_id": "mcp-infra-proof", "test_cmd": test_cmd, "timeout": 60},
                    },
                })
            assert ver is not None
            ver_data = json.loads(ver["result"]["content"][0]["text"])
            self.assertTrue(ver["result"]["isError"], (infra_rc, ver_data))
            self.assertEqual(ver_data["status"], "fail", (infra_rc, ver_data))
            self.assertIn("gate", ver_data, (infra_rc, ver_data))
            self.assertEqual(ver_data["gate"]["status"], "ok")
            r2g = ver_data["proof"]["red_to_green"]
            self.assertFalse(r2g["verified"])
            self.assertEqual(r2g["base_exit_code"], infra_rc)
            self.assertEqual(r2g["head_exit_code"], 0)
            self.assertEqual(ver_data["proof_error"], r2g["reason"])

    def test_verify_change_rejects_head_only_runner_script(self) -> None:
        server = RigLockMCPServer(
            self.repo,
            state_root=self.state_root,
            hmac_key_file=self.key_file,
        )
        acq = server.handle_request({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "acquire_scope",
                "arguments": {
                    "task_id": "mcp-head-only-runner",
                    "paths": ["runner.py"],
                    "risk": "fast",
                    "provider": "openai",
                    "author_dispatch_id": "d-author",
                    "offline": True,
                },
            },
        })
        assert acq is not None
        self.assertFalse(acq["result"]["isError"], acq["result"]["content"][0]["text"])
        worktree = Path(json.loads(acq["result"]["content"][0]["text"])["worktree"])
        (worktree / "runner.py").write_text("pass\n", encoding="utf-8")
        _git(worktree, "add", "runner.py")
        _git(worktree, "commit", "--no-gpg-sign", "-m", "chore: add head-only runner")

        test_cmd = f'"{sys.executable}" -B runner.py'
        ver = server.handle_request({
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "verify_change",
                "arguments": {"task_id": "mcp-head-only-runner", "test_cmd": test_cmd, "timeout": 60},
            },
        })
        assert ver is not None
        ver_data = json.loads(ver["result"]["content"][0]["text"])
        self.assertTrue(ver["result"]["isError"], ver_data)
        self.assertEqual(ver_data["status"], "fail")
        self.assertEqual(ver_data["gate"]["status"], "ok")
        r2g = ver_data["proof"]["red_to_green"]
        self.assertFalse(r2g["verified"])
        self.assertEqual(r2g["head_exit_code"], 0)
        self.assertEqual(ver_data["proof_error"], r2g["reason"])

    def test_verify_change_rejects_windows_missing_command_exit_one(self) -> None:
        server = self._prepare_mcp_task_with_mul("mcp-win-missing-cmd")
        with mock.patch(
            "riglock.tasks.proof._run_test_cmd",
            side_effect=[(1, "'run_check.cmd' is not recognized as an internal or external command"), (0, "ok")],
        ):
            ver = server.handle_request({
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "verify_change",
                    "arguments": {"task_id": "mcp-win-missing-cmd", "test_cmd": "cmd.exe /c run_check.cmd", "timeout": 60},
                },
            })
        assert ver is not None
        ver_data = json.loads(ver["result"]["content"][0]["text"])
        self.assertTrue(ver["result"]["isError"], ver_data)
        self.assertEqual(ver_data["status"], "fail")
        self.assertEqual(ver_data["gate"]["status"], "ok")
        r2g = ver_data["proof"]["red_to_green"]
        self.assertFalse(r2g["verified"])
        self.assertEqual(r2g["base_exit_code"], 1)
        self.assertEqual(r2g["head_exit_code"], 0)
        self.assertEqual(ver_data["proof_error"], r2g["reason"])

    def test_verify_change_genuine_red_to_green_control(self) -> None:
        (self.repo / "src" / "buggy.py").write_text("def double(x: int) -> int:\n    return x + 1\n", encoding="utf-8")
        (self.repo / "runner.py").write_text("from src.buggy import double\nassert double(3) == 6\n", encoding="utf-8")
        _git(self.repo, "add", "src/buggy.py", "runner.py")
        _git(self.repo, "commit", "--no-gpg-sign", "-m", "chore: add buggy module and runner")

        server = RigLockMCPServer(
            self.repo,
            state_root=self.state_root,
            hmac_key_file=self.key_file,
        )
        acq = server.handle_request({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "acquire_scope",
                "arguments": {
                    "task_id": "mcp-genuine-r2g",
                    "paths": ["src/buggy.py"],
                    "risk": "fast",
                    "provider": "openai",
                    "author_dispatch_id": "d-author",
                    "offline": True,
                },
            },
        })
        assert acq is not None
        self.assertFalse(acq["result"]["isError"], acq["result"]["content"][0]["text"])
        worktree = Path(json.loads(acq["result"]["content"][0]["text"])["worktree"])
        (worktree / "src" / "buggy.py").write_text("def double(x: int) -> int:\n    return x * 2\n", encoding="utf-8")
        _git(worktree, "add", "src/buggy.py")
        _git(worktree, "commit", "--no-gpg-sign", "-m", "fix: double returns x * 2")

        test_cmd = f'"{sys.executable}" -B runner.py'
        ver = server.handle_request({
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "verify_change",
                "arguments": {"task_id": "mcp-genuine-r2g", "test_cmd": test_cmd, "timeout": 60},
            },
        })
        assert ver is not None
        ver_data = json.loads(ver["result"]["content"][0]["text"])
        self.assertFalse(ver["result"]["isError"], ver_data)
        self.assertEqual(ver_data["status"], "ok")
        self.assertEqual(ver_data["gate"]["status"], "ok")
        r2g = ver_data["proof"]["red_to_green"]
        self.assertTrue(r2g["verified"])
        self.assertEqual(r2g["base_exit_code"], 1)
        self.assertEqual(r2g["head_exit_code"], 0)
        self.assertNotIn("proof_error", ver_data)

    def test_verify_change_allows_assertion_containing_file_not_found(self) -> None:
        (self.repo / "src" / "cfg.py").write_text("def load_cfg() -> str:\n    return 'missing'\n", encoding="utf-8")
        (self.repo / "test_cfg_runner.py").write_text(
            "from src.cfg import load_cfg\nassert load_cfg() == 'ok', 'file not found: config/settings.json'\n",
            encoding="utf-8",
        )
        _git(self.repo, "add", "src/cfg.py", "test_cfg_runner.py")
        _git(self.repo, "commit", "--no-gpg-sign", "-m", "chore: add cfg and runner")

        server = RigLockMCPServer(
            self.repo,
            state_root=self.state_root,
            hmac_key_file=self.key_file,
        )
        acq = server.handle_request({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "acquire_scope",
                "arguments": {
                    "task_id": "mcp-assert-fnf",
                    "paths": ["src/cfg.py"],
                    "risk": "fast",
                    "provider": "openai",
                    "author_dispatch_id": "d-author",
                    "offline": True,
                },
            },
        })
        assert acq is not None
        self.assertFalse(acq["result"]["isError"], acq["result"]["content"][0]["text"])
        worktree = Path(json.loads(acq["result"]["content"][0]["text"])["worktree"])
        (worktree / "src" / "cfg.py").write_text("def load_cfg() -> str:\n    return 'ok'\n", encoding="utf-8")
        _git(worktree, "add", "src/cfg.py")
        _git(worktree, "commit", "--no-gpg-sign", "-m", "fix: load_cfg returns ok")

        test_cmd = f'"{sys.executable}" -B test_cfg_runner.py'
        ver = server.handle_request({
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "verify_change",
                "arguments": {"task_id": "mcp-assert-fnf", "test_cmd": test_cmd, "timeout": 60},
            },
        })
        assert ver is not None
        ver_data = json.loads(ver["result"]["content"][0]["text"])
        self.assertFalse(ver["result"]["isError"], ver_data)
        self.assertEqual(ver_data["status"], "ok")
        r2g = ver_data["proof"]["red_to_green"]
        self.assertTrue(r2g["verified"])
        self.assertEqual(r2g["base_exit_code"], 1)
        self.assertEqual(r2g["head_exit_code"], 0)
        self.assertNotIn("proof_error", ver_data)

    def test_verify_change_allows_existing_runner_with_head_only_arg(self) -> None:
        (self.repo / "plain.py").write_text(
            "import pathlib, sys\nassert pathlib.Path(sys.argv[1]).is_file(), 'expected target module'\n",
            encoding="utf-8",
        )
        _git(self.repo, "add", "plain.py")
        _git(self.repo, "commit", "--no-gpg-sign", "-m", "chore: add plain runner")

        server = RigLockMCPServer(
            self.repo,
            state_root=self.state_root,
            hmac_key_file=self.key_file,
        )
        acq = server.handle_request({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "acquire_scope",
                "arguments": {
                    "task_id": "mcp-plain-arg",
                    "paths": ["src/new_module.py"],
                    "risk": "fast",
                    "provider": "openai",
                    "author_dispatch_id": "d-author",
                    "offline": True,
                },
            },
        })
        assert acq is not None
        self.assertFalse(acq["result"]["isError"], acq["result"]["content"][0]["text"])
        worktree = Path(json.loads(acq["result"]["content"][0]["text"])["worktree"])
        (worktree / "src" / "new_module.py").write_text("VALUE = 42\n", encoding="utf-8")
        _git(worktree, "add", "src/new_module.py")
        _git(worktree, "commit", "--no-gpg-sign", "-m", "feat: add new_module")

        test_cmd = f'"{sys.executable}" -B plain.py src/new_module.py'
        ver = server.handle_request({
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "verify_change",
                "arguments": {"task_id": "mcp-plain-arg", "test_cmd": test_cmd, "timeout": 60},
            },
        })
        assert ver is not None
        ver_data = json.loads(ver["result"]["content"][0]["text"])
        self.assertFalse(ver["result"]["isError"], ver_data)
        self.assertEqual(ver_data["status"], "ok")
        r2g = ver_data["proof"]["red_to_green"]
        self.assertTrue(r2g["verified"])
        self.assertEqual(r2g["base_exit_code"], 1)
        self.assertEqual(r2g["head_exit_code"], 0)
        self.assertNotIn("proof_error", ver_data)

    def _acquire_and_commit(
        self,
        task_id: str,
        paths: list[str],
        files: dict[str, str],
        commit_msg: str,
    ) -> RigLockMCPServer:
        server = RigLockMCPServer(
            self.repo,
            state_root=self.state_root,
            hmac_key_file=self.key_file,
        )
        acq = server.handle_request({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "acquire_scope",
                "arguments": {
                    "task_id": task_id,
                    "paths": paths,
                    "risk": "fast",
                    "provider": "openai",
                    "author_dispatch_id": "d-author",
                    "offline": True,
                },
            },
        })
        assert acq is not None
        self.assertFalse(acq["result"]["isError"], acq["result"]["content"][0]["text"])
        worktree = Path(json.loads(acq["result"]["content"][0]["text"])["worktree"])
        for rel, content in files.items():
            dest = worktree / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(content, encoding="utf-8")
            _git(worktree, "add", rel)
        _git(worktree, "commit", "--no-gpg-sign", "-m", commit_msg)
        return server

    def _call_verify_change(self, server: RigLockMCPServer, task_id: str, test_cmd: str) -> tuple[dict[str, object], dict[str, object]]:
        ver = server.handle_request({
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "verify_change",
                "arguments": {"task_id": task_id, "test_cmd": test_cmd, "timeout": 60},
            },
        })
        assert ver is not None
        result = ver["result"]
        assert isinstance(result, dict)
        payload = json.loads(result["content"][0]["text"])
        assert isinstance(payload, dict)
        return result, payload

    def test_verify_change_rejects_head_only_node_script(self) -> None:
        node = shutil.which("node")
        server = self._acquire_and_commit(
            "mcp-head-only-node",
            ["missing.js"],
            {"missing.js": "process.exit(0);\n"},
            "chore: add head-only node script",
        )
        if node:
            result, ver_data = self._call_verify_change(server, "mcp-head-only-node", f'"{node}" missing.js')
        else:
            with mock.patch(
                "riglock.tasks.proof._run_test_cmd",
                side_effect=[(1, "Error: Cannot find module 'missing.js'"), (0, "")],
            ):
                result, ver_data = self._call_verify_change(server, "mcp-head-only-node", "node missing.js")
        self.assertTrue(result["isError"], ver_data)
        self.assertEqual(ver_data["status"], "fail")
        proof = ver_data["proof"]
        assert isinstance(proof, dict)
        self.assertFalse(proof["red_to_green"]["verified"])
        self.assertEqual(proof["red_to_green"]["head_exit_code"], 0)

    def test_verify_change_rejects_head_only_python_module(self) -> None:
        server = self._acquire_and_commit(
            "mcp-head-only-mod",
            ["runner.py"],
            {"runner.py": "pass\n"},
            "chore: add head-only module",
        )
        result, ver_data = self._call_verify_change(server, "mcp-head-only-mod", f'"{sys.executable}" -B -m runner')
        self.assertTrue(result["isError"], ver_data)
        self.assertEqual(ver_data["status"], "fail")
        proof = ver_data["proof"]
        assert isinstance(proof, dict)
        self.assertFalse(proof["red_to_green"]["verified"])
        self.assertEqual(proof["red_to_green"]["head_exit_code"], 0)

    def test_verify_change_rejects_head_only_unittest_dotted_module(self) -> None:
        (self.repo / "tests" / "__init__.py").write_text("", encoding="utf-8")
        _git(self.repo, "add", "tests/__init__.py")
        _git(self.repo, "commit", "--no-gpg-sign", "-m", "test: make tests a package")
        test_src = (
            "import unittest\nfrom src.core import add\n\nclass TestNew(unittest.TestCase):\n"
            "    def test_ok(self) -> None:\n        self.assertEqual(add(1, 2), 3)\n"
        )
        server = self._acquire_and_commit(
            "mcp-head-only-ut-mod",
            ["tests/new_test.py"],
            {"tests/new_test.py": test_src},
            "test: add head-only unittest module",
        )
        result, ver_data = self._call_verify_change(
            server, "mcp-head-only-ut-mod", f'"{sys.executable}" -B -m unittest tests.new_test'
        )
        self.assertTrue(result["isError"], ver_data)
        self.assertEqual(ver_data["status"], "fail")
        gate = ver_data["gate"]
        assert isinstance(gate, dict)
        self.assertEqual(gate["status"], "ok")
        proof = ver_data["proof"]
        assert isinstance(proof, dict)
        self.assertFalse(proof["red_to_green"]["verified"])
        self.assertEqual(proof["red_to_green"]["head_exit_code"], 0)

    def test_verify_change_rejects_head_only_unittest_method_selector(self) -> None:
        base_src = (
            "import unittest\nfrom src.core import add\n\nclass TestExisting(unittest.TestCase):\n"
            "    def test_ok(self) -> None:\n        self.assertEqual(add(1, 2), 3)\n"
        )
        head_src = base_src + "    def test_head_only(self) -> None:\n        self.assertEqual(add(2, 3), 5)\n"
        (self.repo / "tests" / "__init__.py").write_text("", encoding="utf-8")
        (self.repo / "tests" / "test_existing.py").write_text(base_src, encoding="utf-8")
        _git(self.repo, "add", "tests/__init__.py", "tests/test_existing.py")
        _git(self.repo, "commit", "--no-gpg-sign", "-m", "test: add existing unittest")

        server = self._acquire_and_commit(
            "mcp-head-only-ut-method",
            ["tests/test_existing.py"],
            {"tests/test_existing.py": head_src},
            "test: add head-only method",
        )
        cmd = f'"{sys.executable}" -B -m unittest tests.test_existing.TestExisting.test_head_only'
        result, ver_data = self._call_verify_change(server, "mcp-head-only-ut-method", cmd)
        self.assertTrue(result["isError"], ver_data)
        self.assertEqual(ver_data["status"], "fail")
        gate = ver_data["gate"]
        assert isinstance(gate, dict)
        self.assertEqual(gate["status"], "ok")
        proof = ver_data["proof"]
        assert isinstance(proof, dict)
        self.assertFalse(proof["red_to_green"]["verified"])
        self.assertEqual(proof["red_to_green"]["head_exit_code"], 0)

    def test_verify_change_rejects_unittest_syntax_error_on_base(self) -> None:
        (self.repo / "tests" / "__init__.py").write_text("", encoding="utf-8")
        (self.repo / "tests" / "test_syntax.py").write_text("def broken(:\n", encoding="utf-8")
        _git(self.repo, "add", "tests/__init__.py", "tests/test_syntax.py")
        _git(self.repo, "commit", "--no-gpg-sign", "-m", "test: broken syntax on base")

        fixed_src = (
            "import unittest\nfrom src.core import add\n\nclass TestFixed(unittest.TestCase):\n"
            "    def test_ok(self) -> None:\n        self.assertEqual(add(1, 2), 3)\n"
        )
        server = self._acquire_and_commit(
            "mcp-ut-syntax",
            ["tests/test_syntax.py"],
            {"tests/test_syntax.py": fixed_src},
            "test: fix syntax error",
        )
        cmd = f'"{sys.executable}" -B -m unittest tests.test_syntax'
        result, ver_data = self._call_verify_change(server, "mcp-ut-syntax", cmd)
        self.assertTrue(result["isError"], ver_data)
        self.assertEqual(ver_data["status"], "fail")
        gate = ver_data["gate"]
        assert isinstance(gate, dict)
        self.assertEqual(gate["status"], "ok")
        proof = ver_data["proof"]
        assert isinstance(proof, dict)
        self.assertFalse(proof["red_to_green"]["verified"])
        self.assertEqual(proof["red_to_green"]["head_exit_code"], 0)

    def test_verify_change_pytest_contract_rejects_exit_two_and_allows_option_values(self) -> None:
        server = self._acquire_and_commit(
            "mcp-pytest-contract",
            ["test_cfg.py"],
            {"test_cfg.py": "CFG = 1\n"},
            "chore: add head-only pytest cfg",
        )
        with mock.patch(
            "riglock.tasks.proof._run_test_cmd",
            side_effect=[(2, "ERROR collecting tests/test_core.py\nSyntaxError: invalid syntax"), (0, "1 passed")],
        ):
            result_err, data_err = self._call_verify_change(
                server, "mcp-pytest-contract", "pytest -c test_cfg.py --rootdir=other tests/test_core.py"
            )
        self.assertTrue(result_err["isError"], data_err)
        self.assertEqual(data_err["status"], "fail")
        proof_err = data_err["proof"]
        assert isinstance(proof_err, dict)
        self.assertFalse(proof_err["red_to_green"]["verified"])

        with mock.patch(
            "riglock.tasks.proof._run_test_cmd",
            side_effect=[(1, "1 failed in 0.05s"), (0, "1 passed in 0.05s")],
        ):
            result_ok, data_ok = self._call_verify_change(
                server, "mcp-pytest-contract", "pytest -c test_cfg.py --rootdir=other tests/test_core.py"
            )
        self.assertFalse(result_ok["isError"], data_ok)
        self.assertEqual(data_ok["status"], "ok")
        proof_ok = data_ok["proof"]
        assert isinstance(proof_ok, dict)
        self.assertTrue(proof_ok["red_to_green"]["verified"])

    def test_verify_change_allows_assertion_containing_command_not_found(self) -> None:
        (self.repo / "src" / "val.py").write_text("X = 0\n", encoding="utf-8")
        (self.repo / "check_val.py").write_text(
            "from src.val import X\nassert X == 1, 'command not found'\n",
            encoding="utf-8",
        )
        _git(self.repo, "add", "src/val.py", "check_val.py")
        _git(self.repo, "commit", "--no-gpg-sign", "-m", "chore: add val and check")

        server = self._acquire_and_commit(
            "mcp-assert-cnf",
            ["src/val.py"],
            {"src/val.py": "X = 1\n"},
            "fix: set X = 1",
        )
        result, ver_data = self._call_verify_change(server, "mcp-assert-cnf", f'"{sys.executable}" -B check_val.py')
        self.assertFalse(result["isError"], ver_data)
        self.assertEqual(ver_data["status"], "ok")
        proof = ver_data["proof"]
        assert isinstance(proof, dict)
        self.assertTrue(proof["red_to_green"]["verified"])
        self.assertEqual(proof["red_to_green"]["base_exit_code"], 1)
        self.assertEqual(proof["red_to_green"]["head_exit_code"], 0)
        self.assertNotIn("proof_error", ver_data)

    def test_unittest_rejects_passing_test_plus_loader_failed_test(self) -> None:
        base_out = (
            ".E\n"
            "======================================================================\n"
            "ERROR: test_broken (unittest.loader._FailedTest.test_broken)\n"
            "----------------------------------------------------------------------\n"
            "ImportError: Failed to import test module: test_broken\n"
            "----------------------------------------------------------------------\n"
            "Ran 2 tests in 0.001s\n\n"
            "FAILED (errors=1)\n"
        )
        with mock.patch(
            "riglock.tasks.proof._run_test_cmd",
            side_effect=[(1, base_out), (0, "Ran 2 tests in 0.001s\n\nOK\n")],
        ):
            r2g = run_red_to_green_proof(
                self.repo, "HEAD~1", "HEAD", f'"{sys.executable}" -B -m unittest discover -s tests'
            )
        self.assertFalse(r2g["verified"], r2g)
        self.assertIn("test loading", r2g["reason"])

    def test_unittest_verbose_allows_real_failure_alongside_loader_error(self) -> None:
        base_out = (
            "test_add (tests.test_core.T.test_add) ... FAIL\n"
            "test_broken (unittest.loader._FailedTest.test_broken) ... ERROR\n"
            "======================================================================\n"
            "ERROR: test_broken (unittest.loader._FailedTest.test_broken)\n"
            "----------------------------------------------------------------------\n"
            "ImportError: Failed to import test module: test_broken\n"
            "======================================================================\n"
            "FAIL: test_add (tests.test_core.T.test_add)\n"
            "----------------------------------------------------------------------\n"
            "AssertionError: 3 != 4\n"
            "----------------------------------------------------------------------\n"
            "Ran 2 tests in 0.001s\n\n"
            "FAILED (failures=1, errors=1)\n"
        )
        with mock.patch(
            "riglock.tasks.proof._run_test_cmd",
            side_effect=[(1, base_out), (0, "Ran 2 tests in 0.001s\n\nOK\n")],
        ):
            r2g = run_red_to_green_proof(
                self.repo, "HEAD~1", "HEAD", f'"{sys.executable}" -B -m unittest discover -s tests -v'
            )
        self.assertTrue(r2g["verified"], r2g)

    def test_pytest_capture_option_value_not_treated_as_missing_target(self) -> None:
        server = self._acquire_and_commit(
            "mcp-pytest-capture",
            ["sys"],
            {"sys": "placeholder\n"},
            "chore: add head-only file named sys",
        )
        with mock.patch(
            "riglock.tasks.proof._run_test_cmd",
            side_effect=[(1, "1 failed in 0.05s"), (0, "1 passed in 0.05s")],
        ):
            result, ver_data = self._call_verify_change(
                server, "mcp-pytest-capture", "pytest --capture sys tests/test_core.py"
            )
        self.assertFalse(result["isError"], ver_data)
        self.assertEqual(ver_data["status"], "ok")
        proof = ver_data["proof"]
        assert isinstance(proof, dict)
        self.assertTrue(proof["red_to_green"]["verified"])

    def test_verify_change_rejects_wrapped_python_script_emitting_ran_zero_tests(self) -> None:
        (self.repo / "src" / "flag.py").write_text("READY = False\n", encoding="utf-8")
        (self.repo / "wrap_runner.py").write_text(
            "import sys\nfrom src.flag import READY\n"
            "if not READY:\n    print('Ran 0 tests in 0.000s')\n    sys.exit(1)\n"
            "print('Ran 1 test in 0.000s\\nOK')\n",
            encoding="utf-8",
        )
        _git(self.repo, "add", "src/flag.py", "wrap_runner.py")
        _git(self.repo, "commit", "--no-gpg-sign", "-m", "chore: add wrapped zero-test runner")

        server = self._acquire_and_commit(
            "mcp-wrap-zero",
            ["src/flag.py"],
            {"src/flag.py": "READY = True\n"},
            "fix: set READY = True",
        )
        result, ver_data = self._call_verify_change(server, "mcp-wrap-zero", f'"{sys.executable}" -B wrap_runner.py')
        self.assertTrue(result["isError"], ver_data)
        self.assertEqual(ver_data["status"], "fail")
        gate = ver_data["gate"]
        assert isinstance(gate, dict)
        self.assertEqual(gate["status"], "ok")
        proof = ver_data["proof"]
        assert isinstance(proof, dict)
        self.assertFalse(proof["red_to_green"]["verified"])
        self.assertEqual(proof["red_to_green"]["base_exit_code"], 1)
        self.assertEqual(proof["red_to_green"]["head_exit_code"], 0)

    def test_verify_change_allows_inherited_unittest_method_selector(self) -> None:
        (self.repo / "tests" / "__init__.py").write_text("", encoding="utf-8")
        (self.repo / "src" / "calc.py").write_text("def triple(x: int) -> int:\n    return x * 2\n", encoding="utf-8")
        test_src = (
            "import unittest\nfrom src.calc import triple\n\n"
            "class BaseTest(unittest.TestCase):\n"
            "    def test_inherited(self) -> None:\n        self.assertEqual(triple(3), 9)\n\n"
            "class ChildTest(BaseTest):\n    pass\n"
        )
        (self.repo / "tests" / "test_inherited.py").write_text(test_src, encoding="utf-8")
        _git(self.repo, "add", "tests/__init__.py", "src/calc.py", "tests/test_inherited.py")
        _git(self.repo, "commit", "--no-gpg-sign", "-m", "test: add inherited unittest method")

        server = self._acquire_and_commit(
            "mcp-ut-inherited",
            ["src/calc.py"],
            {"src/calc.py": "def triple(x: int) -> int:\n    return x * 3\n"},
            "fix: triple returns x * 3",
        )
        cmd = f'"{sys.executable}" -B -m unittest tests.test_inherited.ChildTest.test_inherited'
        result, ver_data = self._call_verify_change(server, "mcp-ut-inherited", cmd)
        self.assertFalse(result["isError"], ver_data)
        self.assertEqual(ver_data["status"], "ok")
        gate = ver_data["gate"]
        assert isinstance(gate, dict)
        self.assertEqual(gate["status"], "ok")
        proof = ver_data["proof"]
        assert isinstance(proof, dict)
        self.assertTrue(proof["red_to_green"]["verified"])
        self.assertEqual(proof["red_to_green"]["base_exit_code"], 1)
        self.assertEqual(proof["red_to_green"]["head_exit_code"], 0)
        self.assertNotIn("proof_error", ver_data)

    def test_python_cli_mcp_handles_non_ascii_utf8_stdin(self) -> None:
        goal_text = "中文目标：添加辅助函数 🚀"
        payload = (
            json.dumps({
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "acquire_scope",
                    "arguments": {
                        "task_id": "mcp-utf8-t1",
                        "paths": ["src/core.py"],
                        "risk": "fast",
                        "provider": "openai",
                        "author_dispatch_id": "d-utf8",
                        "offline": True,
                    },
                },
            }, ensure_ascii=False)
            + "\n"
            + json.dumps({
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "get_sliced_context",
                    "arguments": {"task_id": "mcp-utf8-t1", "goal": goal_text, "max_tokens": 2000},
                },
            }, ensure_ascii=False)
            + "\n"
        ).encode("utf-8")

        env = {k: v for k, v in os.environ.items() if k not in {"PYTHONUTF8", "PYTHONIOENCODING"}}
        env["PYTHONUTF8"] = "0"
        proc = subprocess.run(
            [
                sys.executable, "-B", "-m", "riglock", "mcp",
                "--repo", str(self.repo),
                "--state-root", str(self.state_root),
                "--hmac-key-file", str(self.key_file),
            ],
            input=payload,
            cwd=str(REPO_ROOT),
            capture_output=True,
            env=env,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", errors="replace"))
        lines = [ln for ln in proc.stdout.decode("utf-8").splitlines() if ln.strip()]
        self.assertEqual(len(lines), 2)
        acq = json.loads(lines[0])
        ctx = json.loads(lines[1])
        self.assertFalse(acq["result"]["isError"], acq["result"]["content"][0]["text"])
        self.assertFalse(ctx["result"]["isError"], ctx["result"]["content"][0]["text"])
        ctx_data = json.loads(ctx["result"]["content"][0]["text"])
        self.assertIn(goal_text, ctx_data["prompt"])


class TestPhase5Calibrate(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="riglock_p5_cal_"))
        self.repo = _init_sample_repo(self.tmp)
        self.state_root = self.tmp / "state"
        self.key_file = self.tmp / "secrets" / "hmac.key"

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_calibrate_null_cost_and_hmac_rejection(self) -> None:
        # Three clean fast-path tasks without recorded cost -> cost_per_verified_pr MUST be None
        for i in range(3):
            tid = f"cal-fast-{i}"
            ledger.append_ledger_record(
                self.repo, tid,
                {"event": "prompt", "provider": "openai", "role": "TIER_BUILD", "risk": "fast", "estimated_tokens": 500 + i * 100},
                root=self.state_root, key_file=self.key_file,
            )
            ledger.append_ledger_record(
                self.repo, tid,
                {"event": "gate", "state": "gated", "verdict": "PASS", "provider": "openai", "role": "TIER_BUILD", "risk": "fast", "strike_level": 0},
                root=self.state_root, key_file=self.key_file,
            )
            ledger.append_ledger_record(
                self.repo, tid,
                {"event": "merge", "state": "merged", "provider": "openai", "role": "TIER_BUILD", "risk": "fast", "oracle_direct": True},
                root=self.state_root, key_file=self.key_file,
            )

        # Two high-loop tasks on another group -> promote recommendation
        for i in range(2):
            tid = f"cal-loop-{i}"
            ledger.append_ledger_record(
                self.repo, tid,
                {"event": "gate", "state": "strike_2", "verdict": "FAIL", "provider": "gemini", "role": "TIER_BUILD", "risk": "standard", "strike_level": 2, "same_error_loop": True},
                root=self.state_root, key_file=self.key_file,
            )

        # Inject one tampered ledger record
        tampered_path = ledger.task_dir(self.repo, "cal-fast-0", root=self.state_root) / "ledger.jsonl"
        with tampered_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"task_id": "cal-tampered", "event": "gate", "provider": "fake", "hmac": "deadbeef"}) + "\n")

        cal = calibrate_from_ledger(self.repo, state_root=self.state_root, key_file=self.key_file)
        self.assertEqual(cal["rejected_hmac_records"], 1)
        self.assertEqual(cal["tasks_total"], 5)
        self.assertEqual(cal["verified_merges"], 3)
        self.assertIsNone(cal["cost_per_verified_pr"])

        by_key = {(g["provider"], g["role"], g["risk"]): g for g in cal["groups"]}
        fast_grp = by_key[("openai", "TIER_BUILD", "fast")]
        self.assertEqual(fast_grp["first_pass_yield"], 1.0)
        self.assertEqual(fast_grp["avg_prompt_tokens"], 600.0)
        self.assertIsNone(fast_grp["cost_per_verified_pr"])

        loop_grp = by_key[("gemini", "TIER_BUILD", "standard")]
        self.assertEqual(loop_grp["same_error_loop_rate"], 1.0)
        self.assertEqual(loop_grp["audit_rescue_rate"], 1.0)

        actions = {r["action"] for r in cal["recommendations"]}
        self.assertIn("keep_fast_path", actions)
        self.assertIn("promote_risk_or_audit", actions)

        # Verify stats integration includes calibration section safely
        stats = collect_stats(repo=self.repo, since="all", log_dirs=[self.tmp / "no-logs"])
        self.assertIn("calibration", stats)
        rendered = render_terminal(stats, no_color=True)
        self.assertIn("EMPIRICAL CALIBRATION", rendered)


class TestPhase5DemoAndNodeCLI(unittest.TestCase):
    def test_offline_demo_end_to_end(self) -> None:
        res = run_offline_demo(keep_dir=False)
        self.assertEqual(res["status"], "pass")
        self.assertTrue(res["offline"])
        self.assertIsNone(res["kept_dir"])
        self.assertEqual(res["proof"]["schema"], "riglock-proof-v1")
        self.assertEqual(res["ci_verify"]["status"], "pass")
        self.assertIsNone(res["calibration"]["cost_per_verified_pr"])
        step_names = [s["step"] for s in res["steps"]]
        self.assertEqual(
            step_names,
            ["bootstrap", "high_risk_escalation", "self_approval_rejected", "independent_verify_and_ci", "ledger_and_stats"],
        )

    def test_offline_demo_removes_temp_dir_completely(self) -> None:
        tmp_base = Path(tempfile.gettempdir())
        before = {p.name for p in tmp_base.glob("riglock_offline_demo_*")}
        res = run_offline_demo(keep_dir=False)
        self.assertEqual(res["status"], "pass")
        after = {p.name for p in tmp_base.glob("riglock_offline_demo_*")}
        leaked = sorted(after - before)
        self.assertEqual(leaked, [], f"Leaked demo temp directories: {leaked}")

    def test_package_json_includes_ci_verify_template(self) -> None:
        pkg = json.loads((REPO_ROOT / "package.json").read_text(encoding="utf-8"))
        files = pkg.get("files", [])
        self.assertTrue(
            any(
                entry == "riglock/templates/riglock-ci-verify.yml"
                or entry.endswith("*.yml")
                or entry.endswith("*.yaml")
                for entry in files
            ),
            f"package.json files allowlist does not include riglock-ci-verify.yml: {files}",
        )

    def test_node_cli_forwarding_bootstrap_demo_mcp(self) -> None:
        node_bin = shutil.which("node")
        dist_entry = REPO_ROOT / "dist" / "index.js"
        if not node_bin or not dist_entry.is_file():
            self.skipTest("Node or dist/index.js not built")

        with tempfile.TemporaryDirectory(prefix="riglock_p5_node_") as tmp_dir:
            repo = _init_sample_repo(Path(tmp_dir))

            # bootstrap via Node
            b_proc = subprocess.run(
                [node_bin, str(REPO_ROOT / "bin" / "riglock.js"), "bootstrap", "--repo", str(repo), "--json"],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(b_proc.returncode, 0, b_proc.stderr)
            b_data = json.loads(b_proc.stdout)
            self.assertEqual(b_data["status"], "ok")

            # demo via Node
            d_proc = subprocess.run(
                [node_bin, str(REPO_ROOT / "bin" / "riglock.js"), "demo", "--json"],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(d_proc.returncode, 0, d_proc.stderr)
            d_data = json.loads(d_proc.stdout)
            self.assertEqual(d_data["status"], "pass")

            # mcp via Node: clean stdio pipes with zero stdout banner/pollution
            m_input = (
                '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05"}}\n'
                '{"jsonrpc":"2.0","id":2,"method":"tools/list"}\n'
            )
            m_proc = subprocess.run(
                [node_bin, str(REPO_ROOT / "bin" / "riglock.js"), "mcp", "--repo", str(repo)],
                input=m_input,
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(m_proc.returncode, 0, m_proc.stderr)
            out_lines = [ln for ln in m_proc.stdout.splitlines() if ln.strip()]
            self.assertEqual(len(out_lines), 2, m_proc.stdout)
            init_msg = json.loads(out_lines[0])
            list_msg = json.loads(out_lines[1])
            self.assertEqual(init_msg["id"], 1)
            self.assertEqual(len(list_msg["result"]["tools"]), 8)


if __name__ == "__main__":
    unittest.main()
