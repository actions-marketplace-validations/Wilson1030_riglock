"""Regression tests covering every finding from D:/Temp/audit-stage3-fdf3e3e/AUDIT.md."""

from __future__ import annotations

import concurrent.futures
import json
import subprocess
import sys
import tempfile
import threading
import unittest
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

from riglock import bridge
from riglock.policy.env import scrubbed_env
from riglock.storage.store import StateStore
from riglock.tasks import claims, lander
from riglock.tasks.mcp_server import REQUEST_CANCELLED_CODE


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr or proc.stdout}")
    return proc.stdout.strip()


def _init_fixture(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Fixture")
    _git(repo, "config", "user.email", "fixture@example.invalid")
    (repo / ".gitignore").write_text(".riglock/\n", encoding="utf-8", newline="\n")
    (repo / "src").mkdir(parents=True, exist_ok=True)
    (repo / "src" / "core.py").write_text("def value():\n    return 1\n", encoding="utf-8", newline="\n")
    (repo / "src" / "mid.py").write_text(
        "from src.core import value\ndef middle():\n    return value()\n",
        encoding="utf-8",
        newline="\n",
    )
    (repo / "src" / "leaf.py").write_text(
        "from src.mid import middle\ndef leaf():\n    return middle()\n",
        encoding="utf-8",
        newline="\n",
    )
    (repo / "src" / "other.py").write_text("VALUE = 1\n", encoding="utf-8", newline="\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "--no-gpg-sign", "-m", "base")


class _PresenceProbe(Mapping[str, str]):
    def __init__(self) -> None:
        self.reads: list[str] = []
        self._data = {"OPENAI_API_KEY": "synthetic-secret", "PATH": "synthetic-path"}

    def __iter__(self) -> Iterator[str]:
        return iter(self._data)

    def __len__(self) -> int:
        return len(self._data)

    def __getitem__(self, key: str) -> str:
        self.reads.append(key)
        return self._data[key]


class TestAuditBridgeRegressions(unittest.TestCase):
    def test_3_1_a_orca_argv_selector_effort_and_receipt(self) -> None:
        # Untrusted executable rejected.
        with self.assertRaises(bridge.BridgeError) as ctx:
            bridge.OrcaCLIDriver(executable="fixture-runner").validate_config()
        self.assertEqual(ctx.exception.code, "UNTRUSTED_EXECUTABLE")

        # Invalid effort rejected.
        driver = bridge.OrcaCLIDriver(
            executable="orca",
            agent="codex",
            runner=lambda argv, **_: subprocess.CompletedProcess(argv, 0, '{"dispatch_id":"d1"}', ""),
        )
        with self.assertRaises(bridge.BridgeError) as ctx2:
            driver.dispatch(bridge.DispatchRequest("t", "BUILD", "gpt-5", "bogus", ".", "spec.md", {}))
        self.assertEqual(ctx2.exception.code, "INVALID_EFFORT")

        # Missing agent/terminal selector rejected.
        no_sel = bridge.OrcaCLIDriver(executable="orca")
        with self.assertRaises(bridge.BridgeError) as ctx3:
            no_sel.dispatch(bridge.DispatchRequest("t", "BUILD", "gpt-5", "medium", ".", "spec.md", {}))
        self.assertEqual(ctx3.exception.code, "MISSING_TARGET_SELECTOR")

        # Plain text stdout without JSON receipt fails closed.
        plain_driver = bridge.OrcaCLIDriver(
            executable="orca",
            agent="codex",
            runner=lambda argv, **_: subprocess.CompletedProcess(argv, 0, "not json", ""),
        )
        res = plain_driver.dispatch(bridge.DispatchRequest("t", "BUILD", "gpt-5", "medium", ".", "spec.md", {}))
        self.assertFalse(res.ok)
        self.assertEqual(res.status, "invalid_receipt")

        # Valid launch uses --spec-file and --agent.
        seen: list[str] = []

        def ok_runner(argv: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
            seen.extend(argv)
            return subprocess.CompletedProcess(argv, 0, '{"dispatch_id":"dsp-9","status":"running"}', "")

        ok_driver = bridge.OrcaCLIDriver(executable="orca", agent="codex", runner=ok_runner)
        ok_res = ok_driver.dispatch(bridge.DispatchRequest("t", "BUILD", "gpt-5", "medium", "/wt", "/wt/spec.md", {}))
        self.assertTrue(ok_res.ok)
        self.assertEqual(ok_res.dispatch_id, "dsp-9")
        self.assertIn("--spec-file", seen)
        self.assertNotIn("--spec", seen)
        self.assertIn("--agent", seen)

    def test_3_1_b_provider_endpoint_port_and_429_cooldown(self) -> None:
        with self.assertRaises(bridge.BridgeError) as ctx:
            bridge.OfficialAPIDriver(provider="fake-prov", api_key_env="OPENAI_API_KEY", env={"OPENAI_API_KEY": "x"}).validate_config()
        self.assertEqual(ctx.exception.code, "UNSUPPORTED_PROVIDER")

        with self.assertRaises(bridge.BridgeError) as ctx2:
            bridge.OfficialAPIDriver(
                provider="openai",
                api_key_env="OPENAI_API_KEY",
                endpoint="not-a-url",
                env={"OPENAI_API_KEY": "x"},
            ).validate_config()
        self.assertEqual(ctx2.exception.code, "INVALID_ENDPOINT")

        with self.assertRaises(bridge.BridgeError) as ctx3:
            bridge.create_mode_a_driver("ollama", base_url="http://localhost:99999")
        self.assertEqual(ctx3.exception.code, "INVALID_OLLAMA_PORT")

        calls: list[str] = []

        def rate_limited(req: bridge.DispatchRequest) -> bridge.DispatchResult:
            calls.append(req.task_id)
            return bridge.DispatchResult(False, "official_api", req.task_id, raw={"status_code": 429})

        driver = bridge.OfficialAPIDriver(
            provider="openai",
            api_key_env="OPENAI_API_KEY",
            env={"OPENAI_API_KEY": "x"},
            transport=rate_limited,
        )
        r1 = driver.dispatch(bridge.DispatchRequest("one", "BUILD", "gpt-5", "medium", ".", "spec", {}))
        r2 = driver.dispatch(bridge.DispatchRequest("two", "BUILD", "gpt-5", "medium", ".", "spec", {}))
        self.assertEqual(calls, ["one"])
        self.assertEqual(r1.raw.get("status_code"), 429)
        self.assertEqual(r2.status, "cooldown_open")

    def test_3_1_c_zero_credential_value_reads(self) -> None:
        probe = _PresenceProbe()
        bridge.OfficialAPIDriver(provider="openai", api_key_env="OPENAI_API_KEY", env=probe).validate_config()
        self.assertEqual(probe.reads, [])

        probe.reads.clear()
        cleaned = scrubbed_env(base=probe)
        self.assertNotIn("OPENAI_API_KEY", cleaned)
        self.assertNotIn("OPENAI_API_KEY", probe.reads)

    def test_3_1_d_e_worktree_isolation_collapse_and_capsule_fields(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            _init_fixture(repo)
            with self.assertRaises(bridge.BridgeError) as ctx:
                bridge.build_dispatch_packet(repo, task_id="root", goal="fixture", worktree_dir=repo)
            self.assertEqual(ctx.exception.code, "UNISOLATED_WORKTREE")

            store = StateStore(repo / ".riglock" / "state.db")
            bridge.register_host(store, "custom", ["gpt-6"], capabilities={"can_select_model": False})
            with self.assertRaises(bridge.BridgeError) as ctx2:
                bridge.set_host_tier(store, "custom", "AUDIT", "gemini-pro")
            self.assertEqual(ctx2.exception.code, "MODEL_SELECTION_DISABLED")

            wt_dir = Path(tmp) / "wt-ok"
            pkt = bridge.build_dispatch_packet(repo, task_id="ok", goal="fixture", host_name="custom", store=store, worktree_dir=wt_dir)
            self.assertEqual(pkt["handoff_capsule"]["tier_mode"], "collapsed")
            self.assertEqual(pkt["handoff_capsule"]["audit_orthogonality"], "same_family")
            subprocess.run(["git", "-C", str(repo), "worktree", "remove", "--force", str(wt_dir)], check=False)


class TestAuditClaimsAndLanderRegressions(unittest.TestCase):
    def test_3_3_a_b_shared_worktree_race_transitive_closure_and_owner_release(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "repo"
            _init_fixture(repo)
            first = claims.acquire_claim(repo, owner="alice", issue_or_pr="#1", paths=["src/core.py"], now=1000.0)
            self.assertEqual(first["status"], "ok")

            # Transitive core <- mid <- leaf conflict.
            transitive = claims.acquire_claim(repo, owner="bob", issue_or_pr="#2", paths=["src/leaf.py"], now=1001.0)
            self.assertEqual(transitive["status"], "conflict")

            # Sibling linked worktree shares one claim registry.
            sibling = base / "sibling"
            _git(repo, "worktree", "add", "-b", "sibling", str(sibling))
            cross = claims.acquire_claim(sibling, owner="bob", issue_or_pr="#3", paths=["src/core.py"], now=1002.0)
            self.assertEqual(cross["status"], "conflict")
            subprocess.run(["git", "-C", str(repo), "worktree", "remove", "--force", str(sibling)], check=False)

            # Ownerless release forbidden.
            cid = first["claim"]["claim_id"]
            ownerless = claims.release_claim(repo, cid, now=1003.0)
            self.assertEqual(ownerless["status"], "forbidden")
            self.assertEqual(ownerless["code"], "OWNER_REQUIRED")

            # Concurrent acquire race allows exactly one winner.
            race_repo = base / "race"
            _init_fixture(race_repo)
            with concurrent.futures.ThreadPoolExecutor(2) as pool:
                futs = [
                    pool.submit(claims.acquire_claim, race_repo, owner=name, issue_or_pr="#1", paths=["src/core.py"], now=1000.0)
                    for name in ("alice", "bob")
                ]
                results = [f.result() for f in futs]
            statuses = sorted(r["status"] for r in results)
            self.assertEqual(statuses, ["conflict", "ok"])

    def test_3_3_e_f_g_single_writer_dry_run_gate_objects_and_checked_out(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            _init_fixture(repo)
            _git(repo, "switch", "-c", "conflict")
            (repo / "src" / "core.py").write_text("def value():\n    return 2\n", encoding="utf-8", newline="\n")
            _git(repo, "add", ".")
            _git(repo, "commit", "--no-gpg-sign", "-m", "conflict")
            _git(repo, "switch", "main")
            (repo / "src" / "core.py").write_text("def value():\n    return 3\n", encoding="utf-8", newline="\n")
            _git(repo, "add", ".")
            _git(repo, "commit", "--no-gpg-sign", "-m", "main conflict")

            before_objs = _git(repo, "count-objects", "-v").splitlines()[0]
            chk = lander.check_candidate(repo, "conflict", target_branch="main")
            after_objs = _git(repo, "count-objects", "-v").splitlines()[0]
            self.assertEqual(chk["code"], "MERGE_CONFLICT")
            self.assertEqual(before_objs, after_objs)

            _git(repo, "switch", "-c", "clean")
            (repo / "src" / "other.py").write_text("VALUE = 2\n", encoding="utf-8", newline="\n")
            _git(repo, "add", ".")
            _git(repo, "commit", "--no-gpg-sign", "-m", "clean")
            _git(repo, "switch", "main")

            # Unchecked gate must report unverified, never pass.
            unchecked = lander.check_candidate(repo, "clean", target_branch="main")
            self.assertEqual(unchecked["gate"]["status"], "unverified")
            self.assertFalse(unchecked["gate"]["evaluated"])

            # Dry run preserves queued status for subsequent real run.
            lander.enqueue_candidate(repo, "clean")
            dry = lander.process_next(repo, dry_run=True, gate_fn=lander.default_tree_gate)
            self.assertEqual(dry["status"], "ready")
            self.assertEqual(lander.list_queue(repo)[0]["status"], "queued")

            # Landing while checked out on main refuses dirty index drift.
            checked_out = lander.process_next(repo, gate_fn=lander.default_tree_gate)
            self.assertEqual(checked_out["code"], "TARGET_CHECKED_OUT")
            self.assertEqual(_git(repo, "status", "--porcelain"), "")

            # Detached HEAD lands cleanly with single writer.
            _git(repo, "switch", "--detach", "main")
            lander.enqueue_candidate(repo, "clean")
            lander.enqueue_candidate(repo, "clean")
            barrier = threading.Barrier(2)

            def sync_gate(*_: Any) -> dict[str, Any]:
                try:
                    barrier.wait(5)
                except threading.BrokenBarrierError:
                    pass
                return {"status": "pass", "evaluated": True, "violations": []}

            with concurrent.futures.ThreadPoolExecutor(2) as pool:
                r1, r2 = [f.result() for f in (
                    pool.submit(lander.process_next, repo, gate_fn=sync_gate),
                    pool.submit(lander.process_next, repo, gate_fn=sync_gate),
                )]
            self.assertNotEqual(r1.get("entry_id"), r2.get("entry_id"))
            statuses = sorted(row["status"] for row in lander.list_queue(repo))
            self.assertIn("landed", statuses)


class TestAuditMCPRegressions(unittest.TestCase):
    def test_3_3_c_d_live_cancel_no_poison_and_malformed_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            _init_fixture(repo)
            script = """
import sys, threading
from riglock.tasks.mcp_server import RigLockMCPServer, serve_stdio
original = RigLockMCPServer._call_land_check
def slow(self, args):
    threading.Event().wait(0.5)
    return original(self, args)
RigLockMCPServer._call_land_check = slow
raise SystemExit(serve_stdio(sys.argv[1]))
"""
            with subprocess.Popen(
                [sys.executable, "-u", "-c", script, str(repo)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
            ) as proc:
                assert proc.stdin is not None and proc.stdout is not None
                stdin_pipe = proc.stdin
                stdout_pipe = proc.stdout

                def send(obj: dict[str, Any]) -> None:
                    stdin_pipe.write(json.dumps(obj) + "\n")
                    stdin_pipe.flush()

                def recv() -> dict[str, Any]:
                    line = stdout_pipe.readline()
                    assert line, "unexpected EOF from MCP server"
                    return dict(json.loads(line))

                send({"jsonrpc": "2.0", "id": 22, "method": "tools/call", "params": {
                    "name": "riglock_land_check", "arguments": {"candidate_ref": "main"}, "_meta": {"progressToken": "p"}
                }})
                start = recv()
                self.assertEqual(start["params"]["progress"], 0.0)
                send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 22}})
                cancelled = recv()
                self.assertEqual(cancelled["id"], 22)
                self.assertEqual(cancelled["error"]["code"], REQUEST_CANCELLED_CODE)

                # Unused cancel id 777 must not poison a later request.
                send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 777}})
                send({"jsonrpc": "2.0", "id": 777, "method": "tools/list", "params": {}})
                ok_list = recv()
                self.assertEqual(ok_list["id"], 777)
                self.assertIn("result", ok_list)

                # Malformed unhashable requestId must not crash server.
                send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": []}})
                send({"jsonrpc": "2.0", "id": 44, "method": "ping", "params": {}})
                ping = recv()
                self.assertEqual(ping["id"], 44)
                self.assertEqual(ping["result"], {})
                proc.stdin.close()
                self.assertEqual(proc.wait(timeout=10), 0)


if __name__ == "__main__":
    unittest.main()
