"""Deterministic seeded property-based state-machine tests (pure stdlib).

Covers Stage 3 invariants across hundreds of generated action sequences with zero
external dependencies (no pytest, no hypothesis).
"""

from __future__ import annotations

import random
import tempfile
import unittest
from pathlib import Path

from riglock.bridge import score_models_to_tiers
from riglock.policy.risk import paths_overlap
from riglock.solver import TIERS
from riglock.tasks import claims, lander


class TestStage3PropertyInvariants(unittest.TestCase):
    def test_scope_claim_exclusivity_property(self) -> None:
        owners = ["alice", "bob", "carol", "dave"]
        issues = ["#1", "#2", "#3", "#4", "#5"]
        pool_paths = [
            "src/a.py",
            "src/b.py",
            "src/c.py",
            "src/d.py",
            "src/**",
            "docs/readme.md",
            "docs/*.md",
        ]

        for seed in (7, 42, 1337):
            rng = random.Random(seed)
            now = 1000.0
            with tempfile.TemporaryDirectory() as tmp:
                repo = Path(tmp)
                db_path = repo / ".riglock" / "state.db"
                known_claims: list[tuple[str, str]] = []

                for _step in range(120):
                    action = rng.choice(["acquire", "acquire", "release", "advance_time"])
                    if action == "advance_time":
                        now += rng.uniform(5.0, 90.0)
                    elif action == "release" and known_claims:
                        cid, owner = rng.choice(known_claims)
                        caller = owner if rng.random() < 0.7 else rng.choice(owners)
                        res = claims.release_claim(repo, cid, owner=caller, now=now, db_path=db_path, export=False)
                        if caller != owner and res["status"] == "forbidden":
                            self.assertFalse(res["released"])
                    else:
                        owner = rng.choice(owners)
                        issue = rng.choice(issues)
                        paths = rng.sample(pool_paths, k=rng.randint(1, 2))
                        ttl = rng.uniform(10.0, 120.0)
                        res = claims.acquire_claim(
                            repo,
                            owner=owner,
                            issue_or_pr=issue,
                            paths=paths,
                            ttl_sec=ttl,
                            check_semantic=False,
                            now=now,
                            db_path=db_path,
                            export=False,
                        )
                        if res["status"] == "ok":
                            known_claims.append((res["claim"]["claim_id"], owner))

                    # INVARIANT: no two distinct active (owner, issue_or_pr) claims overlap at `now`.
                    active = claims.list_claims(repo, include_expired=False, now=now, db_path=db_path)
                    for i, left in enumerate(active):
                        self.assertGreater(left["expires_at"], now)
                        for right in active[i + 1 :]:
                            if left["owner"] == right["owner"] and left["issue_or_pr"] == right["issue_or_pr"]:
                                continue
                            for lp in left["paths"]:
                                for rp in right["paths"]:
                                    self.assertFalse(
                                        paths_overlap(lp, rp),
                                        f"seed={seed}: invariant violated by {left} vs {right}",
                                    )

    def test_tier_scorer_collapse_and_coverage_property(self) -> None:
        vocab = [
            "claude-opus-4",
            "claude-sonnet-4",
            "claude-haiku-4",
            "gpt-5-codex",
            "gpt-5-mini",
            "gemini-2.5-pro",
            "gemini-2.5-flash",
            "grok-3",
            "local-llama-3",
        ]
        rng = random.Random(2026)
        for _ in range(150):
            k = rng.randint(0, 6)
            models = [rng.choice(vocab) for _ in range(k)]
            can_select = rng.choice([True, True, False])
            out = score_models_to_tiers(models, can_select_model=can_select)
            self.assertEqual(set(out["tiers"].keys()), set(TIERS))
            unique = {m for m in models if m}
            should_collapse = (not can_select) or len(unique) <= 1
            self.assertEqual(out["tier_mode"] == "collapsed", should_collapse)
            if should_collapse:
                self.assertEqual(out["audit_orthogonality"], "same_family")
            else:
                self.assertIn(out["audit_orthogonality"], ("orthogonal", "same_family"))

    def test_lander_queue_fifo_ordering_property(self) -> None:
        rng = random.Random(99)
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            db_path = repo / ".riglock" / "state.db"
            expected_ids: list[str] = []
            for i in range(40):
                ref = f"feat/branch-{i}-{rng.randint(100, 999)}"
                enq = lander.enqueue_candidate(
                    repo, ref, target_branch="main", owner="bot", issue_or_pr=f"#{i}", now=float(i), db_path=db_path
                )
                expected_ids.append(enq["entry_id"])
            listed = lander.list_queue(repo, db_path=db_path)
            self.assertEqual([e["entry_id"] for e in listed], expected_ids)
            seqs = [e["seq"] for e in listed]
            self.assertEqual(seqs, sorted(seqs))


if __name__ == "__main__":
    unittest.main()
