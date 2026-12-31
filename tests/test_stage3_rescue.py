"""// CHANGED Regression coverage for the a95953e HOLD."""

from __future__ import annotations

import io
import json
import subprocess
import sys
import tempfile
import threading
import unittest
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, Mock, patch

from riglock import bridge
from riglock.storage.store import StateStore
from riglock.tasks import claims, lander, mcp_server, state
from tests.test_stage3_audit_regressions import _git, _init_fixture


class TestRescue(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = Path(temp.name) / "repo"
        _init_fixture(self.repo)

    def commit(self, file: str, data: str) -> None:
        (self.repo / file).write_text(data, encoding="utf-8", newline="\n")
        _git(self.repo, "add", file)
        _git(self.repo, "commit", "-m", file)

    def test_receipt_and_terminal(self) -> None:
        request = bridge.DispatchRequest("id", "BUILD", "model", "medium", ".", "spec", {})
        runner = Mock()
        with self.assertRaises(bridge.BridgeError):
            bridge.OrcaCLIDriver(terminal="term", runner=runner).dispatch(request)
        runner.assert_not_called()
        for raw in ({"dispatch_id": ["id"]}, {"ok": False}, {"status": "cancelled"}, {"status": True}):
            receipt = {"dispatch_id": "id", "status": "running", **raw}
            runner.return_value = subprocess.CompletedProcess([], 0, json.dumps(receipt), "")
            self.assertFalse(bridge.OrcaCLIDriver(agent="a", runner=runner).dispatch(request).ok)

    def test_provider_binding_and_http(self) -> None:
        req = bridge.DispatchRequest("id", "BUILD", "model", "", self.repo.as_posix(), "src/core.py", {})
        config: dict[str, Any] = dict(provider="openai", api_key_env="OPENAI_API_KEY", env={"OPENAI_API_KEY": "dummy"})
        transport = Mock()
        with self.assertRaises(bridge.BridgeError):
            bridge.OfficialAPIDriver(**config, endpoint="https://example.invalid/v1", transport=transport).dispatch(req)
        transport.assert_not_called()
        drivers: list[tuple[str, bridge.WorkerDriver]] = [("HTTPS", bridge.OfficialAPIDriver(**config)),
                                                        ("HTTP", bridge.OllamaDriver())]
        for protocol, driver in drivers:
            with patch("http.client." + protocol + "Connection") as client:
                response = client.return_value.getresponse.return_value
                response.status = 200
                response.read.return_value = b'{"choices":[{"message":{"content":"ok"}}]}'
                self.assertEqual(driver.dispatch(req).output, "ok")
                self.assertEqual(client.return_value.request.call_args.args[:2], ("POST", "/v1/chat/completions"))
                response.status = 429
                response.getheader.return_value = "60"
                self.assertFalse(driver.dispatch(req).ok)
                self.assertEqual(driver.dispatch(req).status, "cooldown_open")
                self.assertEqual(client.return_value.request.call_count, 2)

    def test_foreign_worktree_and_default_claim(self) -> None:
        foreign = self.repo.parent / "foreign"
        linked = self.repo.parent / "linked"
        _init_fixture(foreign)
        _git(foreign, "worktree", "add", "-b", "linked", str(linked))
        with self.assertRaises(bridge.BridgeError) as error:
            bridge.build_dispatch_packet(self.repo, task_id="t", goal="g", worktree_dir=linked)
        self.assertEqual(error.exception.code, "UNISOLATED_WORKTREE")
        claims.acquire_claim(self.repo, owner="a", issue_or_pr="1", paths=["src/core.py"])
        with self.assertRaises(bridge.BridgeError) as error:
            bridge.build_dispatch_packet(self.repo, task_id="t", goal="g", allowed_paths=["src/core.py"])
        self.assertEqual(error.exception.code, "SCOPE_CLAIM_CONFLICT")

    def test_persisted_fixed_profile(self) -> None:
        store = StateStore(self.repo / ".riglock/state.db")
        profile = bridge.register_host(store, "orca", ["gpt-6"], capabilities={"can_select_model": False})["profile"]
        profile.update(tier_mode="multi_tier", audit_orthogonality="orthogonal")
        profile["tiers"]["TIER_AUDIT"].update(model="gemini-pro", family="gemini")
        bridge.save_host_profile(store, profile)
        discovery = bridge.discover_host_level1("orca", store=store)
        packet = bridge.build_dispatch_packet(self.repo, task_id="p", goal="g", host_name="orca", store=store)
        for record in (discovery, packet["handoff_capsule"]):
            self.assertEqual((record["tier_mode"], record["audit_orthogonality"]), ("collapsed", "same_family"))
        self.assertEqual(discovery["profile"]["tiers"]["TIER_AUDIT"]["model"], "gpt-6")

    def test_cancel_during_graph_rolls_back_claim(self) -> None:
        server = mcp_server.RigLockMCPServer(self.repo)

        def cancel(*_: Any) -> dict[str, Any]:
            server.handle_request({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 4}})
            return {}

        args = {"owner": "worker", "issue_or_pr": "1", "paths": ["src/core.py"]}
        with patch.object(claims, "testmap", side_effect=cancel):
            result = server.handle_request({"jsonrpc": "2.0", "method": "tools/call", "id": 4,
                                            "params": {"name": "riglock_claim_scope", "arguments": args}})
        assert result is not None
        self.assertEqual(result["error"]["code"], -32800)
        self.assertEqual(claims.list_claims(self.repo), [])

    def test_default_claim_completes_with_open_stdin(self) -> None:
        command = [sys.executable, "-u", "-m", "riglock", "mcp", "--repo", str(self.repo)]
        with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True, encoding="utf-8") as child, ThreadPoolExecutor(1) as pool:
            assert child.stdin is not None and child.stdout is not None
            args = {"owner": "worker", "issue_or_pr": "1", "paths": ["src/core.py"]}
            msg = {"jsonrpc": "2.0", "method": "tools/call", "id": 1,
                   "params": {"name": "riglock_claim_scope", "arguments": args}}
            child.stdin.write(json.dumps(msg) + "\n")
            child.stdin.flush()
            try:
                result = json.loads(pool.submit(child.stdout.readline).result(timeout=10))
                self.assertEqual(result["id"], 1)
                self.assertFalse(result["result"]["isError"])
                self.assertEqual(claims.list_claims(self.repo)[0]["owner"], "worker")
            finally:
                child.stdin.close()
                try:
                    child.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    child.kill()
                    raise
            self.assertEqual(child.returncode, 0)

    def test_stdio_dependency_order(self) -> None:
        stream = io.StringIO()
        names = ["acquire_scope", "get_sliced_context"]
        messages = [json.dumps({"jsonrpc": "2.0", "method": "tools/call", "id": i, "params": {"name": n}})
                    for i, n in enumerate(names)]
        done, both_submitted = threading.Event(), threading.Event()

        def frames() -> Iterator[str]:
            yield from messages
            both_submitted.set()

        incoming = MagicMock(spec=io.StringIO)
        incoming.__iter__.return_value = frames()

        def acquire(*_: Any) -> dict[str, Any]:
            if not both_submitted.wait(5):
                raise TimeoutError("Reader blocked by first tool")
            done.set()
            return {}

        def lookup(*_: Any) -> dict[str, Any]:
            return {"ready": done.is_set()}

        with patch.object(mcp_server.RigLockMCPServer, "_call_acquire_scope", acquire), \
                patch.object(mcp_server.RigLockMCPServer, "_call_get_sliced_context", lookup):
            mcp_server.serve_stdio(self.repo, stdin=incoming, stdout=stream)
        first, second = map(json.loads, stream.getvalue().splitlines())
        self.assertEqual((first["id"], second["id"], second["result"]["ready"]), (0, 1, True))

    def test_guard_reuses_dedicated_wal_writer(self) -> None:
        beats: list[tuple[int, int]] = []
        done = threading.Event()
        renew = StateStore.renew_lease

        def observe(store: StateStore, scope: str, owner: str, **kwargs: Any) -> dict[str, Any]:
            conn = kwargs["_connection"]
            beats.append((id(conn), conn.execute("PRAGMA synchronous").fetchone()[0]))
            result = renew(store, scope, owner, **kwargs)
            if len(beats) == 3:
                done.set()
            return result

        with patch.object(state, "_GUARD_HEARTBEAT_INTERVAL", 0.02), patch.object(StateStore, "renew_lease", observe):
            with state._repo_guard(self.repo, self.repo, db_path=self.repo / "state.db"):
                self.assertTrue(done.wait(3))
        self.assertEqual(len(set(beats)), 1)
        self.assertEqual(beats[0][1], 1)

    def test_lease_timestamp_after_writer_wait(self) -> None:
        store = StateStore(self.repo / "state.db")
        clock = Mock(return_value=1.0)
        connect = store._connect

        def delayed() -> Any:
            conn = connect()
            conn.set_trace_callback(lambda sql: setattr(clock, "return_value", 5.0) if sql == "BEGIN IMMEDIATE" else None)
            return conn

        with patch.object(store, "_connect", delayed), patch("riglock.storage.store.time.time", clock):
            store.acquire_lease("scope", "a", ttl_sec=0.3)
            self.assertIsNotNone(store.get_lease("scope"))
            clock.return_value = 2.0
            store.renew_lease("scope", "a", ttl_sec=0.3)
            self.assertIsNotNone(store.get_lease("scope"))

    def test_fifo_rebase_and_interruption(self) -> None:
        repo = self.repo
        for branch, file in [("one", "src/other.py"), ("two", "src/core.py")]:
            _git(repo, "switch", "-c", branch, "main")
            self.commit(file, "value = 3\n")
            lander.enqueue_candidate(repo, branch)
        _git(repo, "switch", "--detach", "main")
        with self.assertRaises(RuntimeError):
            lander.process_next(repo, gate_fn=Mock(side_effect=RuntimeError("interrupted")))
        self.assertEqual([r["status"] for r in lander.list_queue(repo)], ["queued", "queued"])
        entered, release = threading.Event(), threading.Event()

        def hold(*_: Any) -> dict[str, Any]:
            entered.set()
            self.assertTrue(release.wait(15))
            return {"status": "pass", "evaluated": True}

        with ThreadPoolExecutor(1) as pool:
            first = pool.submit(lander.process_next, repo, gate_fn=hold)
            try:
                self.assertTrue(entered.wait(15))
                self.assertEqual(lander.process_next(repo)["status"], "busy")
                self.assertEqual([r["status"] for r in lander.list_queue(repo)], ["in_progress", "queued"])
            finally:
                release.set()
            self.assertEqual(first.result()["status"], "landed")
        second = lander.process_next(repo)
        self.assertEqual(second["status"], "landed")
        self.assertEqual(_git(repo, "show", "-s", "--format=%P", "main"), first.result()["merge_commit"])
        self.assertEqual(_git(repo, "rev-parse", "main^{tree}"), second["tree_sha"])

    def test_exact_merged_tree(self) -> None:
        repo = self.repo
        base = "call(\n    x,\n" + "    # space\n" * 10 + ")\n"
        self.commit("call.py", base)
        _git(repo, "switch", "-c", "candidate")
        self.commit("call.py", base.replace(")", "    y,\n)"))
        _git(repo, "switch", "main")
        self.commit("call.py", base.replace("x,", "x=1,"))
        _git(repo, "switch", "--detach", "main")
        before = _git(repo, "rev-parse", "main")
        lander.enqueue_candidate(repo, "candidate")
        result = lander.process_next(repo)
        self.assertEqual(result["code"], "GATE_FAILED")
        self.assertEqual(result["gate"]["checked_files"], ["call.py"])
        self.assertEqual(_git(repo, "rev-parse", "main"), before)

    def test_unicode_gate_and_one_retry(self) -> None:
        repo = self.repo
        _git(repo, "switch", "-c", "candidate")
        self.commit("\u00e9.py", "def broken(:\n")
        _git(repo, "switch", "--detach", "main")
        entry = lander.enqueue_candidate(repo, "candidate", owner="a")["entry_id"]
        self.assertEqual(lander.process_next(repo)["gate"]["checked_files"], ["\u00e9.py"])
        self.assertEqual(lander.repair_inbox(repo, "b"), [])
        self.assertEqual(lander.repair_inbox(repo, "a")[0]["entry_id"], entry)
        self.assertEqual(lander.retry_candidate(repo, entry, "b")["code"], "RETRY_DENIED")
        self.assertEqual(lander.retry_candidate(repo, entry, "a")["status"], "queued")
        self.assertEqual(lander.process_next(repo)["bounce_packet"]["retry_budget"], 0)
        self.assertEqual(lander.retry_candidate(repo, entry, "a")["code"], "RETRY_DENIED")
        lander.enqueue_candidate(repo, "candidate")
        self.assertEqual(lander.process_next(repo, gate_fn=None)["code"], "GATE_REQUIRED")

    def test_linked_target(self) -> None:
        repo = self.repo
        _git(repo, "switch", "-c", "candidate")
        self.commit("file.py", "ok = True\n")
        sibling = repo.parent / "main"
        _git(repo, "worktree", "add", str(sibling), "main")
        lander.enqueue_candidate(repo, "candidate")
        self.assertEqual(lander.process_next(repo)["code"], "TARGET_CHECKED_OUT")
        self.assertEqual(_git(sibling, "status", "--porcelain"), "")

    # // CHANGED Regressions from the 1694d87 independent audit.
    def test_orca_ready_envelope(self) -> None:
        request = bridge.DispatchRequest("id", "VERIFY", "gpt-6.2-sol", "medium", "current", "spec.md", {})
        runner = Mock()
        driver = bridge.OrcaCLIDriver(agent="codex", runner=runner)
        receipt: dict[str, Any] = {"dispatchId": "ctx_fixture", "state": "ready", "agent": "codex",
                                   "model": "gpt-6.2-sol", "effort": "medium"}
        wire = {"ok": True, "result": receipt}
        runner.return_value = subprocess.CompletedProcess([], 0, json.dumps(wire), "")
        result = driver.dispatch(request)
        self.assertTrue(result.ok)
        self.assertEqual((result.dispatch_id, result.status), ("ctx_fixture", "ready"))
        for payload in ({"result": receipt}, {**wire, "ok": False}, {**wire, "ok": 1},
                        {"ok": True, "result": {**receipt, "dispatchId": ["bad"]}},
                        {"ok": True, "result": {**receipt, "state": "pending", "status": "running"}},
                        {"ok": True, "result": {**receipt, "state": "outcome_unknown"}}):
            runner.return_value = subprocess.CompletedProcess([], 0, json.dumps(payload), "")
            self.assertFalse(driver.dispatch(request).ok)

    def test_orphan_bounces_and_fifo_continues(self) -> None:
        repo = self.repo
        before = _git(repo, "rev-parse", "main")
        _git(repo, "switch", "-c", "good")
        self.commit("good.py", "VALUE = 2\n")
        _git(repo, "switch", "--orphan", "orphan")
        self.commit("orphan.py", "VALUE = 3\n")
        for branch in ("orphan", "good"):
            lander.enqueue_candidate(repo, branch, owner="fixture")
        result = lander.process_next(repo)
        self.assertEqual(result["code"], "MERGE_CONFLICT")
        self.assertIn("no common ancestor", result["bounce_packet"]["reason"])
        self.assertEqual(lander.repair_inbox(repo, "fixture")[0]["retry_budget"], 1)
        self.assertEqual(_git(repo, "rev-parse", "main"), before)
        self.assertEqual(lander.process_next(repo)["status"], "landed")
        self.assertEqual([row["status"] for row in lander.list_queue(repo)], ["bounced", "landed"])
        self.assertEqual(_git(repo, "rev-parse", "main"), _git(repo, "rev-parse", "good"))

    def test_sibling_switch_before_and_inside_publication(self) -> None:
        repo = self.repo
        sibling = repo.parent / "sibling"
        before = _git(repo, "rev-parse", "main")
        _git(repo, "switch", "-c", "candidate")
        self.commit("src/other.py", "VALUE = 2\n")
        _git(repo, "worktree", "add", "--detach", str(sibling), "main")
        original = lander._git

        def switch_first(path: Path, *args: str, **kwargs: Any) -> subprocess.CompletedProcess[str]:
            if args[0] == "update-ref":
                _git(sibling, "switch", "main")
            return original(path, *args, **kwargs)

        lander.enqueue_candidate(repo, "candidate")
        with patch.object(lander, "_git", switch_first):
            self.assertEqual(lander.process_next(repo)["code"], "TARGET_CHECKED_OUT")
        self.assertEqual(_git(repo, "rev-parse", "main"), before)
        self.assertEqual(_git(sibling, "status", "--porcelain"), "")
        _git(sibling, "switch", "--detach", "main")
        run = subprocess.run
        attempted = threading.Event()

        def switch_during(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
            if "update-ref" in cmd:
                attempt = run(["git", "switch", "main"], cwd=sibling, stdin=subprocess.DEVNULL,
                              timeout=10, capture_output=True)
                self.assertNotEqual(attempt.returncode, 0)
                self.assertIn(b"index.lock", attempt.stderr)
                attempted.set()
            return run(cmd, **kwargs)

        lander.enqueue_candidate(repo, "candidate")
        with patch.object(subprocess, "run", switch_during):
            self.assertEqual(lander.process_next(repo)["status"], "landed")
        self.assertTrue(attempted.is_set())
        self.assertEqual(_git(sibling, "status", "--porcelain"), "")
        _git(sibling, "switch", "main")
        self.assertEqual(_git(sibling, "status", "--porcelain"), "")

    def test_busy_checkout_preserves_existing_lock(self) -> None:
        repo = self.repo
        _git(repo, "switch", "-c", "feature")
        self.commit("candidate.py", "VALUE = 1\n")
        original = _git(repo, "rev-parse", "main")
        lander.enqueue_candidate(repo, "feature")
        existing = repo / ".git/HEAD.lock"
        existing.write_bytes(b"owned by Git")
        self.assertEqual(lander.process_next(repo)["code"], "CHECKOUT_BUSY")
        self.assertEqual(existing.read_bytes(), b"owned by Git")
        self.assertFalse((repo / ".git/index.lock").exists())
        self.assertEqual(_git(repo, "rev-parse", "main"), original)

    def test_merge_base_command_failure_requeues(self) -> None:
        repo = self.repo
        lander.enqueue_candidate(repo, "main")
        original = lander._git

        def fail(path: Path, *args: str, **kwargs: Any) -> subprocess.CompletedProcess[str]:
            if args[0] == "merge-base":
                return subprocess.CompletedProcess(args, 128, "", "fixture I/O failure")
            return original(path, *args, **kwargs)

        with patch.object(lander, "_git", fail), self.assertRaises(subprocess.CalledProcessError):
            lander.process_next(repo)
        self.assertEqual(lander.list_queue(repo)[0]["status"], "queued")
