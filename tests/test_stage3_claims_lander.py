"""Stage 3 Step 3.3 unit & adversarial tests for claims and lander."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any

from riglock.tasks import claims, lander


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr or proc.stdout}")
    return proc


def _init_repo(repo: Path) -> None:
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "riglock-test@example.com")
    _git(repo, "config", "user.name", "RigLock Test")
    (repo / "src").mkdir(parents=True, exist_ok=True)
    (repo / "src" / "shared.py").write_text("def helper(x: int) -> int:\n    return x + 1\n", encoding="utf-8", newline="\n")
    (repo / "src" / "consumer.py").write_text(
        "from src.shared import helper\n\ndef run(x: int) -> int:\n    return helper(x)\n",
        encoding="utf-8",
        newline="\n",
    )
    (repo / "src" / "unrelated.py").write_text("FLAG = True\n", encoding="utf-8", newline="\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "--no-gpg-sign", "-m", "initial")


class TestScopeClaims(unittest.TestCase):
    def test_acquire_conflict_expiry_and_release(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_repo(repo)

            r1 = claims.acquire_claim(
                repo,
                owner="alice",
                issue_or_pr="#10",
                paths=["src/unrelated.py"],
                ttl_sec=60.0,
                now=1000.0,
            )
            self.assertEqual(r1["status"], "ok")
            claim_id = r1["claim"]["claim_id"]

            # Exported JSON exists and uses LF newlines.
            export_file = repo / claims.CLAIMS_EXPORT_REL
            self.assertTrue(export_file.is_file())
            self.assertNotIn(b"\r\n", export_file.read_bytes())
            data = json.loads(export_file.read_text(encoding="utf-8"))
            self.assertEqual(len(data["claims"]), 1)

            # Overlapping glob from different owner fails closed.
            r2 = claims.acquire_claim(
                repo,
                owner="bob",
                issue_or_pr="#11",
                paths=["src/*.py"],
                ttl_sec=60.0,
                now=1010.0,
            )
            self.assertEqual(r2["status"], "conflict")
            self.assertEqual(r2["code"], "SCOPE_CLAIM_CONFLICT")
            self.assertEqual(r2["conflicts"][0]["conflict_type"], "path_overlap")

            # Same owner + same issue can refresh its claim.
            r1_refresh = claims.acquire_claim(
                repo,
                owner="alice",
                issue_or_pr="#10",
                paths=["src/unrelated.py"],
                ttl_sec=120.0,
                now=1020.0,
            )
            self.assertEqual(r1_refresh["status"], "ok")
            self.assertEqual(r1_refresh["claim"]["claim_id"], claim_id)

            # Wrong owner cannot release.
            bad_rel = claims.release_claim(repo, claim_id, owner="bob", now=1025.0)
            self.assertEqual(bad_rel["status"], "forbidden")

            # Expired claim no longer blocks bob.
            r3 = claims.acquire_claim(
                repo,
                owner="bob",
                issue_or_pr="#11",
                paths=["src/unrelated.py"],
                ttl_sec=60.0,
                now=2000.0,
            )
            self.assertEqual(r3["status"], "ok")

    def test_semantic_impact_closure_conflict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_repo(repo)

            r1 = claims.acquire_claim(
                repo,
                owner="alice",
                issue_or_pr="#20",
                paths=["src/shared.py"],
                ttl_sec=60.0,
                check_semantic=True,
                now=1000.0,
            )
            self.assertEqual(r1["status"], "ok")

            # src/consumer.py imports src.shared.helper -> semantic_impact conflict!
            r2 = claims.acquire_claim(
                repo,
                owner="bob",
                issue_or_pr="#21",
                paths=["src/consumer.py"],
                ttl_sec=60.0,
                check_semantic=True,
                now=1005.0,
            )
            self.assertEqual(r2["status"], "conflict")
            self.assertEqual(r2["conflicts"][0]["conflict_type"], "semantic_impact")
            self.assertIn("src/consumer.py", r2["conflicts"][0]["overlapping"])

            # Disjoint unrelated file succeeds cleanly.
            r3 = claims.acquire_claim(
                repo,
                owner="carol",
                issue_or_pr="#22",
                paths=["src/unrelated.py"],
                ttl_sec=60.0,
                check_semantic=True,
                now=1005.0,
            )
            self.assertEqual(r3["status"], "ok")


class TestLanderMergeQueue(unittest.TestCase):
    def test_check_candidate_ready_conflict_claim_and_gate_bounce(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_repo(repo)
            main_before = _git(repo, "rev-parse", "main").stdout.strip()

            # Create clean branch modifying src/unrelated.py.
            _git(repo, "checkout", "-b", "feat/clean")
            (repo / "src" / "unrelated.py").write_text("FLAG = False\n", encoding="utf-8", newline="\n")
            _git(repo, "add", "src/unrelated.py")
            _git(repo, "commit", "--no-gpg-sign", "-m", "clean change")
            _git(repo, "checkout", "main")

            ready = lander.check_candidate(repo, "feat/clean", target_branch="main")
            self.assertEqual(ready["status"], "ready")
            self.assertTrue(ready["tree_sha"])
            self.assertIsNone(ready["bounce_packet"])

            # Gate failure bounces without polluting main.
            def failing_gate(_r: Path, _c: str, _t: str, _p: list[str]) -> dict[str, Any]:
                return {"status": "fail", "violations": [{"code": "TEST_FAIL", "message": "boom"}]}

            gate_bounce = lander.check_candidate(repo, "feat/clean", target_branch="main", gate_fn=failing_gate)
            self.assertEqual(gate_bounce["status"], "bounced")
            self.assertEqual(gate_bounce["code"], "GATE_FAILED")
            self.assertEqual(gate_bounce["bounce_packet"]["code"], "GATE_FAILED")

            # Active scope claim from another owner bounces.
            claims.acquire_claim(
                repo,
                owner="alice",
                issue_or_pr="#99",
                paths=["src/unrelated.py"],
                ttl_sec=600.0,
                now=1000.0,
            )
            claim_bounce = lander.check_candidate(
                repo,
                "feat/clean",
                target_branch="main",
                owner="bob",
                issue_or_pr="#100",
                now=1010.0,
            )
            self.assertEqual(claim_bounce["status"], "bounced")
            self.assertEqual(claim_bounce["code"], "SCOPE_CLAIM_CONFLICT")

            # Create conflicting branch against main.
            _git(repo, "checkout", "-b", "feat/conflict")
            (repo / "src" / "shared.py").write_text("def helper(x: int) -> int:\n    return x + 2\n", encoding="utf-8", newline="\n")
            _git(repo, "add", "src/shared.py")
            _git(repo, "commit", "--no-gpg-sign", "-m", "branch edit")
            _git(repo, "checkout", "main")
            (repo / "src" / "shared.py").write_text("def helper(x: int) -> int:\n    return x + 99\n", encoding="utf-8", newline="\n")
            _git(repo, "add", "src/shared.py")
            _git(repo, "commit", "--no-gpg-sign", "-m", "main edit")

            conflict_res = lander.check_candidate(
                repo, "feat/conflict", target_branch="main", check_claims=False
            )
            self.assertEqual(conflict_res["status"], "bounced")
            self.assertEqual(conflict_res["code"], "MERGE_CONFLICT")
            self.assertIn("src/shared.py", conflict_res["bounce_packet"]["conflict_files"])
            self.assertNotEqual(main_before, _git(repo, "rev-parse", "main").stdout.strip())

    def test_enqueue_and_process_next_single_writer_land(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_repo(repo)
            main_before = _git(repo, "rev-parse", "main").stdout.strip()

            _git(repo, "checkout", "-b", "feat/land-me")
            (repo / "src" / "unrelated.py").write_text("FLAG = False\nVALUE = 42\n", encoding="utf-8", newline="\n")
            _git(repo, "add", "src/unrelated.py")
            _git(repo, "commit", "--no-gpg-sign", "-m", "land me")
            _git(repo, "checkout", "--detach", "main")

            q = lander.enqueue_candidate(repo, "feat/land-me", target_branch="main", owner="alice", issue_or_pr="#7")
            self.assertEqual(q["status"], "queued")

            # Empty queue after landing; first process_next lands atomically.
            res = lander.process_next(repo, gate_fn=lander.default_tree_gate)
            self.assertEqual(res["status"], "landed")
            self.assertTrue(res["merge_commit"])
            main_after = _git(repo, "rev-parse", "main").stdout.strip()
            self.assertNotEqual(main_before, main_after)
            self.assertEqual(main_after, res["merge_commit"])

            empty = lander.process_next(repo)
            self.assertEqual(empty["status"], "empty")


if __name__ == "__main__":
    unittest.main()
