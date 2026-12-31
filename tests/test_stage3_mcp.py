"""Stage 3 Step 3.3 tests for async MCP server features and new tools."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any

from riglock.tasks.mcp_server import (
    SUPPORTED_PROTOCOL_VERSIONS,
    RigLockMCPServer,
)


def _init_repo(repo: Path) -> None:
    def _git(*args: str) -> None:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(repo),
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        if proc.returncode != 0:
            raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr}")

    _git("init", "-b", "main")
    _git("config", "user.email", "riglock-test@example.com")
    _git("config", "user.name", "RigLock Test")
    (repo / "src").mkdir(parents=True, exist_ok=True)
    (repo / "src" / "mod.py").write_text("X = 1\n", encoding="utf-8", newline="\n")
    _git("add", "src/mod.py")
    _git("commit", "--no-gpg-sign", "-m", "initial")


def _parse_tool_payload(resp: dict[str, Any] | None) -> dict[str, Any]:
    assert resp is not None
    text = str(resp["result"]["content"][0]["text"])
    loaded = json.loads(text)
    assert isinstance(loaded, dict)
    return loaded


class TestAsyncMCPServer(unittest.TestCase):
    def test_protocol_negotiation_and_level1_discovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            server = RigLockMCPServer(tmp)
            resp = server.handle_request(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-03-26",
                        "clientInfo": {"name": "OpenBot", "version": "1.0"},
                    },
                }
            )
            assert resp is not None
            self.assertEqual(resp["result"]["protocolVersion"], "2025-03-26")
            self.assertTrue(resp["result"]["capabilities"]["progress"])
            self.assertTrue(resp["result"]["capabilities"]["cancellation"])
            self.assertEqual(resp["result"]["riglockDiscovery"]["host_name"], "openbot")

            # Unknown version negotiates to latest supported version.
            resp2 = server.handle_request(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "initialize",
                    "params": {"protocolVersion": "2099-01-01"},
                }
            )
            assert resp2 is not None
            self.assertEqual(resp2["result"]["protocolVersion"], SUPPORTED_PROTOCOL_VERSIONS[-1])

    def test_cancellation_and_progress_notifications(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            progress_events: list[dict[str, Any]] = []
            server = RigLockMCPServer(tmp, progress_sink=progress_events.append)

            # Unused cancel requestId must NOT poison a later request with the same id.
            self.assertIsNone(
                server.handle_request(
                    {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 99}}
                )
            )
            ok_resp = server.handle_request({"jsonrpc": "2.0", "id": 99, "method": "tools/list"})
            assert ok_resp is not None
            self.assertIn("result", ok_resp)

            # Malformed unhashable requestId must be safely ignored.
            self.assertIsNone(
                server.handle_request(
                    {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": []}}
                )
            )

            # Progress notifications emitted around tools/call when _meta.progressToken is set.
            call_resp = server.handle_request(
                {
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {
                        "name": "riglock_register_host",
                        "arguments": {"host_name": "custom-bot", "models": ["gpt-5", "claude-opus-4"]},
                        "_meta": {"progressToken": "tok-abc"},
                    },
                }
            )
            assert call_resp is not None
            self.assertFalse(call_resp["result"]["isError"])
            self.assertEqual(len(progress_events), 2)
            self.assertEqual(progress_events[0]["params"]["progressToken"], "tok-abc")
            self.assertEqual(progress_events[0]["params"]["progress"], 0.0)
            self.assertEqual(progress_events[1]["params"]["progress"], 100.0)

    def test_stage3_tools_and_pr34_fail_closed_verify_change(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_repo(repo)
            server = RigLockMCPServer(repo)

            # tools/list includes all 8 tools (4 legacy + 4 Stage 3).
            tools_resp = server.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            assert tools_resp is not None
            names = {t["name"] for t in tools_resp["result"]["tools"]}
            self.assertTrue(
                {
                    "acquire_scope",
                    "get_sliced_context",
                    "verify_change",
                    "record_invariant",
                    "riglock_register_host",
                    "riglock_set_tier",
                    "riglock_claim_scope",
                    "riglock_land_check",
                }.issubset(names)
            )

            # Register host + override tier.
            reg = server.handle_request(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "riglock_register_host",
                        "arguments": {"host_name": "rex", "models": ["claude-opus-4", "gpt-5-codex"]},
                    },
                }
            )
            self.assertEqual(_parse_tool_payload(reg)["status"], "ok")

            ov = server.handle_request(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "riglock_set_tier",
                        "arguments": {"host_name": "rex", "tier": "VERIFY", "model": "gpt-5", "effort": "high"},
                    },
                }
            )
            self.assertEqual(_parse_tool_payload(ov)["tier"], "TIER_VERIFY")

            # Claim scope + conflict check.
            c1 = server.handle_request(
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {
                        "name": "riglock_claim_scope",
                        "arguments": {"owner": "alice", "issue_or_pr": "#1", "paths": ["src/mod.py"]},
                    },
                }
            )
            self.assertEqual(_parse_tool_payload(c1)["status"], "ok")

            c2 = server.handle_request(
                {
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {
                        "name": "riglock_claim_scope",
                        "arguments": {"owner": "bob", "issue_or_pr": "#2", "paths": ["src/mod.py"]},
                    },
                }
            )
            assert c2 is not None
            self.assertTrue(c2["result"]["isError"])
            self.assertEqual(_parse_tool_payload(c2)["status"], "conflict")

            # Land check on clean branch passes; with conflicting claim bounces.
            subprocess.run(["git", "checkout", "-b", "feat/x"], cwd=str(repo), capture_output=True, check=True)
            (repo / "src" / "mod.py").write_text("X = 2\n", encoding="utf-8", newline="\n")
            subprocess.run(["git", "add", "src/mod.py"], cwd=str(repo), capture_output=True, check=True)
            subprocess.run(["git", "commit", "--no-gpg-sign", "-m", "x"], cwd=str(repo), capture_output=True, check=True)
            subprocess.run(["git", "checkout", "main"], cwd=str(repo), capture_output=True, check=True)

            land_bounced = server.handle_request(
                {
                    "jsonrpc": "2.0",
                    "id": 6,
                    "method": "tools/call",
                    "params": {
                        "name": "riglock_land_check",
                        "arguments": {"candidate_ref": "feat/x", "owner": "bob", "issue_or_pr": "#2"},
                    },
                }
            )
            assert land_bounced is not None
            self.assertTrue(land_bounced["result"]["isError"])
            self.assertEqual(_parse_tool_payload(land_bounced)["code"], "SCOPE_CLAIM_CONFLICT")

            land_ok = server.handle_request(
                {
                    "jsonrpc": "2.0",
                    "id": 7,
                    "method": "tools/call",
                    "params": {
                        "name": "riglock_land_check",
                        "arguments": {"candidate_ref": "feat/x", "owner": "alice", "issue_or_pr": "#1"},
                    },
                }
            )
            assert land_ok is not None
            self.assertFalse(land_ok["result"]["isError"])
            self.assertEqual(_parse_tool_payload(land_ok)["status"], "ready")

            # PR #34 regression check: invalid test_cmd fails closed.
            bad_verify = server.handle_request(
                {
                    "jsonrpc": "2.0",
                    "id": 8,
                    "method": "tools/call",
                    "params": {
                        "name": "verify_change",
                        "arguments": {"task_id": "t1", "test_cmd": "   "},
                    },
                }
            )
            assert bad_verify is not None
            self.assertTrue(bad_verify["result"]["isError"])
            self.assertEqual(_parse_tool_payload(bad_verify)["code"], "INVALID_TEST_CMD")


if __name__ == "__main__":
    unittest.main()
