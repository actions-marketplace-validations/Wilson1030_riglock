"""// CHANGED Regressions for the 15 PR #38 review threads."""
from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

from riglock import bridge
from riglock.harnesses import git_gate
from riglock.storage.store import LeaseContentionError, StateStore
from riglock.tasks import claims, lander, mcp_server, prompt, state
from tests.test_stage3_audit_regressions import _git, _init_fixture


class ReviewTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo = self.root / "repo"
        _init_fixture(self.repo)
        root = patch.object(git_gate, "WORKTREE_ROOT", self.root / "wt")
        root.start()
        self.addCleanup(root.stop)
        self.manager = state.TaskManager(self.repo, state_root=self.root / "tasks", hmac_key_file=self.root / "key")

    def commit(self, name: str, content: str, repo: Path | None = None) -> None:
        path = repo or self.repo
        (path / name).write_text(content, encoding="utf-8", newline="\n")
        _git(path, "add", name)
        _git(path, "commit", "-m", name)

    def test_fixed_effort_and_completion(self) -> None:
        store = StateStore(self.root / "state.db")
        bridge.register_host(store, "orca", [{"model": "gpt-5", "effort": "minimal"}],
                             capabilities={"can_select_model": False})
        profile = bridge.discover_host_level1("orca", store=store)["profile"]
        self.assertEqual(profile["tiers"]["TIER_BUILD"]["effort"], "minimal")
        packet = bridge.build_dispatch_packet(self.repo, task_id="t", goal="g", store=store, host_name="orca")
        self.assertEqual(packet["effort"], "minimal")
        completion = Path(packet["spec_file"]).read_text(encoding="utf-8").split("## Completion")[1]
        self.assertIn("riglock check", completion)

    def test_packet_id_validation(self) -> None:
        for name in ("a/b", "../outside", str(self.root), " bad", "a..b"):
            with self.assertRaises(bridge.BridgeError) as caught:
                bridge.build_dispatch_packet(self.repo, task_id=name, goal="g")
            self.assertEqual(caught.exception.code, "INVALID_TASK_ID")
        self.assertFalse((self.root / "spec.md").exists())
        self.assertFalse((self.repo / ".riglock").exists())
        paths = [bridge.build_dispatch_packet(self.repo, task_id=name, goal="g")["worktree"] for name in ("a", "a-")]
        self.assertNotEqual(*paths)

    def test_core_audit_family(self) -> None:
        store = StateStore(self.root / "state.db")
        bridge.register_host(store, "orca", ["claude-opus-4", "gpt-5-codex"])
        packet = bridge.build_dispatch_packet(self.repo, task_id="t", goal="g", store=store, host_name="orca",
                                              tier="CORE", risk="high")
        self.assertEqual(packet["handoff_capsule"]["builder_family"], "anthropic")
        for record in (packet, packet["handoff_capsule"]):
            self.assertEqual(record["audit_orthogonality"], "same_family")

    def test_cli_errors(self) -> None:
        for args, code in [
            (["claim", "acquire", "--owner", " ", "--issue", "1", "--paths", "a"], "INVALID_OWNER"),
            (["land", "enqueue", " "], "EMPTY_CANDIDATE"),
            (["bridge", "packet", "--task-id", "t", "--goal", "g", "--paths", "../a"], "INVALID_CLAIM_PATH"),
        ]:
            proc = subprocess.run([sys.executable, "-m", "riglock", *args, "--repo", str(self.repo), "--json"],
                                  capture_output=True, stdin=subprocess.DEVNULL, timeout=15)
            self.assertNotEqual(proc.returncode, 0)
            self.assertEqual(json.loads(proc.stdout)["code"], code)
            self.assertNotIn(b"Traceback", proc.stderr)

    def claim(self, owner: str, path: str) -> dict[str, Any]:
        return claims.acquire_claim(self.repo, owner=owner, issue_or_pr="1", paths=[path], check_semantic=False)

    def test_claim_path_contract(self) -> None:
        for name in ("/src/a.py", "src/../src/a.py", "C:\\src\\a.py", "//host/share/a"):
            with self.assertRaises(claims.ClaimError):
                self.claim("a", name)
        self.assertEqual(self.claim("a", ".")["claim"]["paths"], ["**"])
        for name in ("a.py", "src/a.py"):
            self.assertEqual(self.claim("b", name)["status"], "conflict")

    def test_reacquire_extends(self) -> None:
        first = self.claim("a", "a.py")["claim"]
        second = self.claim("a", "b.py")["claim"]
        self.assertEqual(first["claim_id"], second["claim_id"])
        self.assertEqual(claims.list_claims(self.repo)[0]["paths"], ["a.py", "b.py"])
        self.assertEqual(self.claim("b", "a.py")["status"], "conflict")

    def test_export_lock_and_atomic_replace(self) -> None:
        self.claim("a", "a.py")
        dest = (self.repo / ".riglock/claims.json").resolve()  # // CHANGED Resolve runner temp aliases.
        original = Path.replace
        replacements: list[Path] = []

        def inspect(path: Path, target: Path) -> Path:
            self.assertTrue(target.samefile(dest))
            self.assertEqual(len(json.loads(dest.read_bytes())["claims"]), 1)
            self.assertEqual(len(json.loads(path.read_bytes())["claims"]), 2)
            conn = sqlite3.connect(dest.parent / "state.db", timeout=0)
            try:
                with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                    conn.execute("BEGIN IMMEDIATE")
            finally:
                conn.close()
            replacements.append(target.resolve())
            return original(path, target)

        with patch.object(Path, "replace", inspect):
            self.claim("b", "b.py")
        self.assertEqual(replacements, [dest])  # // CHANGED Path.replace is synchronous.
        self.assertEqual(json.loads(dest.read_bytes())["claims"], claims.list_claims(self.repo))

    def test_ttl_after_graph(self) -> None:
        clock = Mock(return_value=10.0)

        def graph(*args: Any) -> dict[str, Any]:
            clock.return_value = 50.0
            return {}

        with patch.object(claims, "testmap", graph), patch("riglock.tasks.claims.time.time", clock):
            result = claims.acquire_claim(self.repo, owner="a", issue_or_pr="1", paths=["a"], ttl_sec=1)
        self.assertEqual(result["claim"]["expires_at"], 51.0)

    def test_second_parent_base(self) -> None:
        repo = self.repo
        _git(repo, "branch", "feature")
        self.commit("b", "v1")
        _git(repo, "switch", "feature")
        self.commit("a", "feature")
        _git(repo, "merge", "--no-edit", "main")
        _git(repo, "switch", "main")
        self.commit("b", "v2")
        _git(repo, "switch", "--detach")
        lander.enqueue_candidate(repo, "feature")
        self.assertEqual(lander.process_next(repo)["status"], "landed")
        self.assertEqual(_git(repo, "show", "main:b"), "v2")
        self.assertEqual(_git(repo, "show", "main:a"), "feature")

    def test_claim_during_gate(self) -> None:
        before = _git(self.repo, "rev-parse", "main")
        _git(self.repo, "switch", "-c", "feature")
        self.commit("a.py", "value = 1")
        lander.enqueue_candidate(self.repo, "feature")

        def gate(*args: Any) -> dict[str, Any]:
            self.assertEqual(self.claim("other", "a.py")["status"], "ok")
            return {"status": "pass"}

        self.assertEqual(lander.process_next(self.repo, gate_fn=gate)["code"], "SCOPE_CLAIM_CONFLICT")
        self.assertEqual(_git(self.repo, "rev-parse", "main"), before)

    def test_writer_held_at_publication(self) -> None:
        _git(self.repo, "switch", "-c", "feature")
        self.commit("x", "ok")
        lander.enqueue_candidate(self.repo, "feature")
        original = lander._git
        seen = threading.Event()

        def inspect(path: Path, *args: str, **kwargs: Any) -> subprocess.CompletedProcess[str]:
            if args[0] == "update-ref":
                conn = sqlite3.connect(self.repo / ".riglock/state.db", timeout=0)
                try:
                    with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                        conn.execute("BEGIN IMMEDIATE")
                finally:
                    conn.close()
                seen.set()
            return original(path, *args, **kwargs)

        with patch.object(lander, "_git", inspect):
            self.assertEqual(lander.process_next(self.repo)["status"], "landed")
        self.assertTrue(seen.is_set())

    def test_invalid_git_bytes_do_not_block_fifo(self) -> None:
        _git(self.repo, "switch", "-c", "feature")
        self.commit("x", "ok")
        for _ in range(2):
            lander.enqueue_candidate(self.repo, "feature")
        original = lander._bytes

        def invalid(repo: Path, *args: str) -> bytes:
            return b"bad\xff.py\0" if args[0] == "diff" else original(repo, *args)

        with patch.object(lander, "_bytes", invalid):
            self.assertEqual(lander.process_next(self.repo)["code"], "INVALID_CANDIDATE_ENCODING")
        self.assertEqual(lander.process_next(self.repo)["status"], "landed")
        self.assertEqual([row["status"] for row in lander.list_queue(self.repo)], ["bounced", "landed"])

    def test_duplicate_during_write(self) -> None:
        server = mcp_server.RigLockMCPServer(self.repo)
        msg = {"jsonrpc": "2.0", "method": "tools/call", "id": 7,
               "params": {"name": "riglock_register_host", "arguments": {"host_name": "x", "models": ["gpt-5"]}}}
        entered, release = threading.Event(), threading.Event()

        def pause(*args: Any, **kwargs: Any) -> dict[str, Any]:
            entered.set()
            self.assertTrue(release.wait(5))
            return {"status": "ok"}

        with patch.object(mcp_server, "register_host", pause), ThreadPoolExecutor(1) as pool:
            first = pool.submit(server.handle_request, msg)
            try:
                self.assertTrue(entered.wait(5))
                server.handle_request({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 7}})
                duplicate = server.handle_request(msg)
                assert duplicate is not None
                self.assertEqual(duplicate["error"]["code"], -32600)
            finally:
                release.set()
            result = first.result()
            assert result is not None
            self.assertFalse(result["result"]["isError"])
        self.assertNotIn(7, server._in_flight)

    def test_optional_diff_timeout(self) -> None:
        timeout = subprocess.TimeoutExpired("git", 30)
        for effects in ([timeout], [subprocess.CompletedProcess([], 0, "", ""), timeout]):
            with patch.object(subprocess, "run", side_effect=effects):
                self.assertEqual(prompt._git_diff_summary(self.repo, "main"), "")

    def test_timeout_after_worktree_registration(self) -> None:
        original = state._git

        def timeout(path: Path, *args: str, **kwargs: Any) -> subprocess.CompletedProcess[str]:
            result = original(path, *args, **kwargs)
            if args[:2] == ("worktree", "add"):
                admin = Path(_git(Path(args[-2]), "rev-parse", "--absolute-git-dir"))
                (admin / "locked").write_bytes(b"initializing")
                raise subprocess.TimeoutExpired(args, 30)
            return result

        with patch.object(state, "_git", timeout), self.assertRaises(state.TaskError) as caught:
            self.manager.init("example")
        self.assertEqual(caught.exception.code, "WORKTREE_TIMEOUT")
        self.assertFalse(self.manager._worktree_path("example").exists())
        self.assertNotIn("task/example", _git(self.repo, "branch", "--list"))
        self.assertEqual(self.manager.init("example")["state"], "approved")

    def test_rebase_timeout_aborts(self) -> None:
        init = self.manager.init("example")
        wt = Path(init["worktree"])
        self.commit("same", "task", wt)
        self.commit("same", "main")
        original = state._git

        def timeout(path: Path, *args: str, **kwargs: Any) -> subprocess.CompletedProcess[str]:
            result = original(path, *args, **kwargs)
            if args == ("rebase", "main"):
                self.assertNotEqual(result.returncode, 0)
                raise subprocess.TimeoutExpired(args, 30)
            return result

        with patch.object(state, "_git", timeout), self.assertRaises(state.TaskError) as caught:
            self.manager._prepare_worktree(self.manager.load("example"))
        self.assertEqual(caught.exception.code, "REBASE_FAILED")
        self.assertEqual(_git(wt, "branch", "--show-current"), "task/example")
        self.assertEqual(_git(wt, "status", "--porcelain"), "")

    def test_merge_timeout_reconciles_only_exact_parents(self) -> None:
        init = self.manager.init("example", paths=["notes.md"], author_dispatch_id="auth")
        self.commit("notes.md", "documentation only\n", Path(init["worktree"]))
        self.assertEqual(self.manager.gate("example", dispatch_id="auth")["state"], "ready_to_merge")
        original = state._git
        complete = False

        def timeout(path: Path, *args: str, **kwargs: Any) -> subprocess.CompletedProcess[str]:
            if args[0] == "merge":
                if complete:
                    original(path, *args, **kwargs).check_returncode()
                else:
                    _git(path, "restore", "--source", args[2], "--staged", "--worktree", "--", "notes.md")
                    self.assertIn("notes.md", _git(path, "diff", "--cached", "--name-only"))
                raise subprocess.TimeoutExpired(args, 30)
            return original(path, *args, **kwargs)

        with patch.object(state, "_git", timeout):
            with self.assertRaises(state.TaskError) as caught:
                self.manager.merge("example")
            self.assertEqual(caught.exception.code, "MERGE_FAILED")
            self.assertIn("notes.md", str(caught.exception))
            self.assertIsNotNone(self.manager.load("example")["lock"])
            self.assertEqual(_git(self.repo, "diff", "--cached", "--name-only"), "")
            self.assertEqual(_git(self.repo, "status", "--porcelain"), "?? notes.md")
            (self.repo / "notes.md").unlink()
            complete = True
            result = self.manager.merge("example")
        self.assertEqual(result["merged_sha"], _git(self.repo, "rev-parse", "main"))
        saved = self.manager.load("example")
        self.assertEqual(saved["state"], "merged")
        self.assertIsNone(saved["lock"])

    def test_wal_promotion_contention(self) -> None:
        store = StateStore(self.root / "test.db")
        conn = Mock()
        conn.execute.side_effect = [None, sqlite3.OperationalError("database is locked"), None, None]
        with patch.object(sqlite3, "connect", return_value=conn):
            self.assertIs(store._connect(), conn)
        self.assertEqual([c.args[0] for c in conn.execute.call_args_list].count("PRAGMA journal_mode=WAL"), 2)
        conn.execute.side_effect = sqlite3.OperationalError("disk I/O error")
        with patch.object(sqlite3, "connect", return_value=conn), self.assertRaises(LeaseContentionError):
            store._connect()
        conn.close.assert_called_once()

    # // CHANGED PR #38 follow-up review.
    def test_dispatch_timeout_and_initializing_checkout(self) -> None:
        original = bridge._git
        target = self.root / "worker"

        def timeout(path: Path, *args: str, **kwargs: Any) -> subprocess.CompletedProcess[str]:
            result = original(path, *args, **kwargs)
            if args[:2] == ("worktree", "add"):
                admin = Path(_git(target, "rev-parse", "--absolute-git-dir"))
                (admin / "locked").write_bytes(b"initializing")
                raise subprocess.TimeoutExpired(args, 30)
            return result

        def packet() -> None:
            bridge.build_dispatch_packet(self.repo, task_id="worker", goal="g", worktree_dir=target)

        with patch.object(bridge, "_git", timeout), self.assertRaises(bridge.BridgeError) as caught:
            packet()
        self.assertEqual(caught.exception.code, "WORKTREE_TIMEOUT")
        self.assertFalse(target.exists())
        self.assertNotIn("riglock/worker", _git(self.repo, "branch"))
        _git(self.repo, "worktree", "add", "-b", "riglock/worker", str(target))
        _git(self.repo, "worktree", "lock", "--reason", "initializing", str(target))
        edited = target / "src/core.py"
        edited.write_bytes(b"worker edit\n")
        with self.assertRaises(bridge.BridgeError) as caught:
            packet()
        self.assertEqual(caught.exception.code, "WORKTREE_INITIALIZING")
        _git(self.repo, "worktree", "unlock", str(target))
        packet()
        self.assertEqual(edited.read_bytes(), b"worker edit\n")

    def test_graph_outside_writer_and_fresh_claims(self) -> None:
        _git(self.repo, "switch", "-c", "feature")
        self.commit("x", "ok")
        lander.enqueue_candidate(self.repo, "feature")

        def gate(*args: Any) -> dict[str, Any]:
            self.claim("a", "other")
            return {"status": "pass"}

        def scan(repo: Path) -> dict[str, Any]:
            self.assertEqual(self.claim("b", "x")["status"], "ok")
            return {}

        with patch.object(lander, "testmap", side_effect=scan) as graph:
            result = lander.process_next(self.repo, gate_fn=gate)
        graph.assert_called_once()
        self.assertEqual(result["code"], "SCOPE_CLAIM_CONFLICT")

    def test_ref_timeout_returns_only_confirmed_result(self) -> None:
        _git(self.repo, "switch", "-c", "feature")
        self.commit("x", "ok")
        lander.enqueue_candidate(self.repo, "feature")
        original = lander._git
        complete = False

        def timeout(path: Path, *args: str, **kwargs: Any) -> subprocess.CompletedProcess[str]:
            if args[0] == "update-ref":
                if complete:
                    original(path, *args, **kwargs).check_returncode()
                raise subprocess.TimeoutExpired(args, 30)
            return original(path, *args, **kwargs)

        with patch.object(lander, "_git", timeout), patch.object(lander, "testmap") as graph:
            with self.assertRaises(subprocess.TimeoutExpired):
                lander.process_next(self.repo)
            self.assertEqual(lander.list_queue(self.repo)[0]["status"], "queued")
            complete = True
            result = lander.process_next(self.repo)
            graph.assert_not_called()
        self.assertEqual(result["status"], "landed")
        self.assertEqual(result, lander.list_queue(self.repo)[0]["result"])
        self.assertEqual(result["merge_commit"], _git(self.repo, "rev-parse", "main"))

    def test_restore_preserves_unrelated_changes(self) -> None:
        repo = self.repo
        before = _git(repo, "rev-parse", "main")
        _git(repo, "switch", "-c", "feature")
        self.commit("src/core.py", "task\n")
        self.commit("notes.md", "task\n")
        _git(repo, "switch", "main")
        _git(repo, "restore", "--source", "feature", "--staged", "--worktree", "--", "src/core.py", "notes.md")
        (repo / "src/core.py").write_bytes(b"user edit\n")
        (repo / "extra.txt").write_bytes(b"unrelated\n")
        _git(repo, "add", "extra.txt")
        remaining = state._restore_incomplete_merge(repo, before, "feature")
        self.assertEqual(_git(repo, "diff", "--cached", "--name-only"), "extra.txt")
        self.assertEqual((repo / "src/core.py").read_bytes(), b"user edit\n")
        self.assertTrue((repo / "notes.md").exists())
        self.assertEqual(sorted(remaining), ["notes.md", "src/core.py"])

    # // CHANGED Reproduce timeout recovery with real Git metadata and worktrees.
    def test_commit_msg_timeout_quits_only_matching_merge(self) -> None:
        repo = self.repo
        main = _git(repo, "rev-parse", "main")
        init = self.manager.init("example", paths=["notes.md"], author_dispatch_id="auth")
        wt = Path(init["worktree"])
        self.commit("notes.md", "task\n", wt)
        head = _git(wt, "rev-parse", "HEAD")
        self.assertEqual(self.manager.gate("example", dispatch_id="auth")["state"], "ready_to_merge")
        hook = repo / ".git/hooks/commit-msg"
        hook.parent.mkdir(exist_ok=True)
        _git(repo, "config", "core.hooksPath", hook.parent.as_posix())
        hook.write_bytes(
            b"#!/bin/sh\ntouch .git/entered\n"
            b"for i in 1 2 3 4 5 6 7 8 9 10; do\n"
            b"  test -f .git/release && break\n  sleep 1\ndone\nexit 1\n"
        )
        hook.chmod(0o755)
        marker = repo / ".git/MERGE_HEAD"
        original = state._git

        def timeout(path: Path, *args: str, **kwargs: Any) -> subprocess.CompletedProcess[str]:
            if args[:2] != ("merge", "--no-ff"):
                return original(path, *args, **kwargs)
            with subprocess.Popen(["git", *args], cwd=path, stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
                try:
                    for _ in range(200):
                        if (repo / ".git/entered").exists():
                            break
                        time.sleep(0.05)
                    self.assertTrue((repo / ".git/entered").exists())
                    self.assertEqual(marker.read_text().strip(), head)
                    state._restore_incomplete_merge(repo, main, main)
                    self.assertTrue(marker.exists())
                    proc.wait(timeout=0.1)
                    self.fail("merge exited before the blocked hook timed out")
                finally:
                    proc.kill()
                    (repo / ".git/release").touch()
                    proc.communicate(timeout=15)

        with patch.object(state, "_git", timeout), self.assertRaises(state.TaskError) as caught:
            self.manager.merge("example")
        self.assertEqual(caught.exception.code, "MERGE_FAILED")
        self.assertIn("notes.md", str(caught.exception))
        self.assertFalse(marker.exists())
        self.assertEqual(_git(repo, "diff", "--cached", "--name-only"), "")
        self.assertTrue((repo / "notes.md").exists())
        (repo / "notes.md").unlink()
        hook.unlink()
        self.commit("later.txt", "ordinary")
        self.assertEqual(_git(repo, "show", "-s", "--format=%P"), main)

    def test_lander_bounces_recursion_error_and_continues_fifo(self) -> None:
        _git(self.repo, "switch", "-c", "deep", "main")
        self.commit("deep.py", "x = " + " + ".join(["1"] * 4000) + "\n")
        _git(self.repo, "switch", "-c", "good", "main")
        self.commit("good.py", "VALUE = 1\n")
        _git(self.repo, "switch", "--detach", "main")
        lander.enqueue_candidate(self.repo, "deep", owner="a", issue_or_pr="#1")
        lander.enqueue_candidate(self.repo, "good", owner="b", issue_or_pr="#2")
        real_compile = compile

        def guarded_compile(source: Any, filename: Any, mode: str, *args: Any, **kwargs: Any) -> Any:
            if filename == "deep.py":
                raise RecursionError("maximum recursion depth exceeded during compilation")
            return real_compile(source, filename, mode, *args, **kwargs)

        with patch("builtins.compile", side_effect=guarded_compile):
            first = lander.process_next(self.repo)
            self.assertEqual(first["status"], "bounced")
            self.assertEqual(first["gate"]["violations"][0]["code"], "SYNTAX_ERROR")
            second = lander.process_next(self.repo)
            self.assertEqual(second["status"], "landed", second)

    def test_mcp_initialize_survives_busy_state_db(self) -> None:
        import sqlite3
        from riglock.storage import store as store_mod

        db = self.repo / ".riglock" / "state.db"
        db.parent.mkdir(parents=True, exist_ok=True)
        store = store_mod.StateStore(db)
        bridge.register_host(store, "orca", ["base-model-a", "base-model-b"], mode="mode_a")
        bridge.set_host_tier(store, "orca", "BUILD", "custom-build-override", effort="high")

        lock = sqlite3.connect(db, isolation_level=None)
        lock.execute("PRAGMA journal_mode=DELETE")
        lock.execute("BEGIN EXCLUSIVE")
        init_msg = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2024-11-05", "clientInfo": {"name": "orca"}},
        }
        try:
            server = mcp_server.RigLockMCPServer(self.repo)
            with patch.object(store_mod, "BUSY_TIMEOUT_MS", 10):
                resp = server.handle_request(init_msg)
            assert resp is not None
            self.assertIn("result", resp)
            degraded = resp["result"]["riglockDiscovery"]
            self.assertEqual(degraded["level"], 1)
            self.assertEqual(degraded["host_name"], "orca")
            self.assertFalse(degraded["needs_registration"])
            self.assertNotIn("registration_hint", degraded)
            self.assertTrue(degraded["profile_lookup_degraded"])
            self.assertEqual(degraded["profile_status"], "unavailable")
        finally:
            lock.execute("ROLLBACK")
            lock.close()

        server = mcp_server.RigLockMCPServer(self.repo)
        with patch.object(store_mod, "BUSY_TIMEOUT_MS", 10):
            resp = server.handle_request(init_msg)
        assert resp is not None
        self.assertIn("result", resp)
        recovered = resp["result"]["riglockDiscovery"]
        self.assertEqual(recovered["level"], 2)
        self.assertFalse(recovered["needs_registration"])
        self.assertTrue(recovered["has_model_map"])
        self.assertNotIn("profile_lookup_degraded", recovered)
        self.assertEqual(recovered["profile"]["tiers"]["TIER_BUILD"]["model"], "custom-build-override")
        self.assertEqual(recovered["profile"]["tiers"]["TIER_BUILD"]["effort"], "high")

    def test_restore_preserves_untracked_descendants(self) -> None:
        repo = self.repo
        self.commit("a", "original")
        main = _git(repo, "rev-parse", "main")
        _git(repo, "switch", "-c", "feature")
        _git(repo, "rm", "a")
        (repo / "a").mkdir()
        self.commit("a/child", "task")
        _git(repo, "switch", "main")
        exclude = repo / ".git/info/exclude"
        exclude.parent.mkdir(exist_ok=True)
        exclude.write_bytes(b"a/ignored\n")
        for name in ("user", "ignored"):
            with self.subTest(name=name):
                _git(repo, "read-tree", "--reset", "-u", "feature")
                user = repo / "a" / name
                user.write_bytes(b"user")
                state._restore_incomplete_merge(repo, main, "feature")
                self.assertEqual(user.read_bytes(), b"user")
                self.assertEqual(_git(repo, "diff", "--cached", "--name-only"), "")
                user.unlink()

    def test_dispatch_timeout_serializes_checkout_reuse(self) -> None:
        target = self.root / "worker"
        original = bridge._git
        lock = self.repo / ".git/riglock-dispatch.lock"
        probe = """
import sys
with open(sys.argv[1], 'a+b') as handle:
    try:
        if sys.platform == 'win32':
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        sys.exit(42)
"""

        def probe_lock() -> int:
            return subprocess.run([sys.executable, "-c", probe, str(lock)], timeout=10,
                                  stdin=subprocess.DEVNULL, check=False).returncode

        observed: list[int] = []

        def timeout(path: Path, *args: str, **kwargs: Any) -> subprocess.CompletedProcess[str]:
            if args[0] in ("show-ref", "update-ref") or args[:2] == ("worktree", "add"):
                observed.append(probe_lock())
            if args[:2] == ("worktree", "add"):
                raise subprocess.TimeoutExpired(args, 30)
            return original(path, *args, **kwargs)

        with patch.object(bridge, "_git", timeout), self.assertRaises(bridge.BridgeError) as caught:
            bridge._resolve_or_create_worktree(self.repo, "worker", worktree_dir=target)
        self.assertEqual(caught.exception.code, "WORKTREE_TIMEOUT")
        self.assertEqual(observed, [42, 42, 42])
        self.assertEqual(probe_lock(), 0)
        bridge._resolve_or_create_worktree(self.repo, "worker", worktree_dir=target)
        self.assertEqual(_git(target, "branch", "--show-current"), "riglock/worker")
