"""Stage 3 Step 3.1 unit & adversarial tests for riglock.bridge."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any

from riglock.bridge import (
    BRIDGE_SCHEMA,
    LOGICAL_TIERS,
    MOUNT_BUNDLE_SCHEMA,
    BridgeError,
    DispatchRequest,
    DispatchResult,
    OfficialAPIDriver,
    OllamaDriver,
    OrcaCLIDriver,
    build_dispatch_packet,
    create_mode_a_driver,
    discover_host_level1,
    export_bot_mount_bundle,
    load_host_profile,
    normalize_tier,
    register_host,
    score_models_to_tiers,
    set_host_tier,
)
from riglock.dispatch_policy import verify_handoff_capsule
from riglock.solver import TIERS
from riglock.storage.store import StateStore


def _init_git_repo(repo: Path) -> None:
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
    (repo / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8", newline="\n")
    _git("add", "src/app.py")
    _git("commit", "--no-gpg-sign", "-m", "initial")


class TestBridgeTiersAndDrivers(unittest.TestCase):
    def test_eight_logical_tiers_match_solver(self) -> None:
        self.assertEqual(len(LOGICAL_TIERS), 8)
        self.assertEqual(tuple(f"TIER_{t}" for t in LOGICAL_TIERS), TIERS)
        self.assertEqual(normalize_tier("build"), "TIER_BUILD")
        self.assertEqual(normalize_tier("TIER_AUDIT"), "TIER_AUDIT")
        with self.assertRaises(BridgeError) as ctx:
            normalize_tier("TIER_UNKNOWN")
        self.assertEqual(ctx.exception.code, "INVALID_TIER")

    def test_mode_a_driver_allowlist_and_compliance(self) -> None:
        for forbidden in ("claude", "codex", "cursor", "cookie", "oauth", "subscription"):
            with self.assertRaises(BridgeError) as ctx:
                create_mode_a_driver(forbidden)
            self.assertEqual(ctx.exception.code, "FORBIDDEN_DRIVER")

        with self.assertRaises(BridgeError) as ctx2:
            create_mode_a_driver("orca", executable="/usr/bin/claude-wrapper")
        self.assertEqual(ctx2.exception.code, "COMPLIANCE_VIOLATION")

    def test_orca_driver_dispatch_mock_runner(self) -> None:
        captured: list[list[str]] = []

        def fake_runner(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            captured.append(list(argv))
            return subprocess.CompletedProcess(
                args=argv,
                returncode=0,
                stdout=json.dumps({"dispatch_id": "dsp-123", "status": "running"}),
                stderr="",
            )

        driver = OrcaCLIDriver(executable="orca", agent="codex", runner=fake_runner)
        req = DispatchRequest(
            task_id="t-1",
            tier="BUILD",
            mapped_model="gpt-5-codex",
            effort="medium",
            worktree="/tmp/wt-t1",
            spec_file="/tmp/wt-t1/spec.md",
            handoff_capsule={"schema": "riglock-handoff-capsule-v1"},
        )
        res = driver.dispatch(req)
        self.assertTrue(res.ok)
        self.assertEqual(res.dispatch_id, "dsp-123")
        self.assertEqual(captured[0][:3], ["orca", "orchestration", "worker-start"])
        self.assertIn("--spec-file", captured[0])
        self.assertIn("--agent", captured[0])

    def test_official_api_driver_presence_only_validation(self) -> None:
        with self.assertRaises(BridgeError) as ctx:
            OfficialAPIDriver(provider="openai", api_key_env="UNKNOWN_KEY", env={}).validate_config()
        self.assertEqual(ctx.exception.code, "PROVIDER_KEY_MISMATCH")

        with self.assertRaises(BridgeError) as ctx2:
            OfficialAPIDriver(provider="openai", api_key_env="OPENAI_API_KEY", env={}).validate_config()
        self.assertEqual(ctx2.exception.code, "MISSING_API_KEY_PRESENCE")

        def ok_transport(req: DispatchRequest) -> DispatchResult:
            return DispatchResult(ok=True, driver="official_api", task_id=req.task_id)

        driver = OfficialAPIDriver(
            provider="openai",
            api_key_env="OPENAI_API_KEY",
            transport=ok_transport,
            env={"OPENAI_API_KEY": "present-not-read"},
        )
        req = DispatchRequest("t-2", "CORE", "gpt-5", "high", "/wt", "/spec", {})
        self.assertTrue(driver.dispatch(req).ok)

    def test_ollama_driver_loopback_only(self) -> None:
        with self.assertRaises(BridgeError) as ctx:
            OllamaDriver(base_url="https://evil.example.com:11434").validate_config()
        self.assertEqual(ctx.exception.code, "NON_LOOPBACK_OLLAMA_URL")
        OllamaDriver(base_url="http://127.0.0.1:11434").validate_config()
        OllamaDriver(base_url="http://localhost:11434").validate_config()


class TestDiscoveryAndModeBPacket(unittest.TestCase):
    def test_level1_discovery_known_and_unknown_hosts(self) -> None:
        orca = discover_host_level1("Orca Desktop", env={"OPENAI_API_KEY": "1", "ANTHROPIC_API_KEY": "1"})
        self.assertEqual(orca["level"], 1)
        self.assertEqual(orca["host_name"], "orca")
        self.assertEqual(orca["mode"], "mode_a")
        # Without a registered model map, discovery must NOT overstate multi_tier/orthogonal.
        self.assertEqual(orca["tier_mode"], "collapsed")
        self.assertEqual(orca["audit_orthogonality"], "same_family")
        self.assertFalse(orca["has_model_map"])
        self.assertTrue(orca["needs_registration"])
        self.assertEqual(orca["present_key_names"], ["ANTHROPIC_API_KEY", "OPENAI_API_KEY"])

        bot = discover_host_level1("OpenManusBot", env={})
        self.assertEqual(bot["level"], 1)
        self.assertEqual(bot["host_name"], "openmanus")
        self.assertEqual(bot["mode"], "mode_b")
        self.assertEqual(bot["tier_mode"], "collapsed")

        unknown = discover_host_level1("BrandNewAgentOS", env={})
        self.assertEqual(unknown["level"], 3)
        self.assertTrue(unknown["needs_registration"])
        self.assertEqual(unknown["tier_mode"], "collapsed")
        self.assertEqual(unknown["audit_orthogonality"], "same_family")

    def test_level2_register_host_and_set_tier_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / ".riglock" / "state.db")
            reg = register_host(
                store,
                "MyBotHost",
                models=["claude-opus-4", "gpt-5-codex", "gemini-2.5-flash", "grok-3"],
                capabilities={"can_select_model": True, "can_resume": True, "native_worktree": False},
            )
            self.assertEqual(reg["status"], "ok")
            profile = load_host_profile(store, "mybothost")
            self.assertIsNotNone(profile)
            assert profile is not None
            self.assertEqual(profile["tier_mode"], "multi_tier")
            self.assertEqual(set(profile["tiers"].keys()), set(TIERS))

            # Level 1 discovery should now surface the persisted Level 2 profile.
            disc = discover_host_level1("MyBotHost", env={}, store=store)
            self.assertEqual(disc["level"], 2)
            self.assertFalse(disc["needs_registration"])

            # Override BUILD tier explicitly.
            ov = set_host_tier(store, "mybothost", "BUILD", "claude-sonnet-4", effort="high")
            self.assertEqual(ov["tier"], "TIER_BUILD")
            self.assertEqual(ov["entry"]["model"], "claude-sonnet-4")

    def test_level3_single_model_collapse(self) -> None:
        single = score_models_to_tiers(["local-llama-3"])
        self.assertEqual(single["tier_mode"], "collapsed")
        self.assertEqual(single["audit_orthogonality"], "same_family")
        self.assertEqual(len({v["model"] for v in single["tiers"].values()}), 1)

        forced = score_models_to_tiers(["claude-opus-4", "gpt-5"], can_select_model=False)
        self.assertEqual(forced["tier_mode"], "collapsed")
        self.assertEqual(forced["audit_orthogonality"], "same_family")

    def test_mode_b_dispatch_packet_creates_isolated_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            _init_git_repo(repo)
            wt_dir = root / "wt-task-42"

            store = StateStore(repo / ".riglock" / "state.db")
            register_host(store, "openbot", models=["claude-opus-4", "gpt-5-codex"])

            pkt = build_dispatch_packet(
                repo,
                task_id="task-42",
                tier="CORE",
                goal="Implement deterministic cache helper",
                allowed_paths=["src/app.py"],
                verify_commands=["python -m unittest"],
                risk="high",
                host_name="openbot",
                store=store,
                worktree_dir=wt_dir,
            )
            self.assertEqual(pkt["schema"], BRIDGE_SCHEMA)
            self.assertEqual(pkt["tier"], "TIER_CORE")
            self.assertTrue(Path(pkt["worktree"]).is_dir())
            self.assertTrue(Path(pkt["spec_file"]).is_file())
            self.assertTrue(Path(pkt["handoff_capsule_path"]).is_file())
            ok, errs = verify_handoff_capsule(pkt["handoff_capsule"])
            self.assertTrue(ok, f"Invalid handoff capsule: {errs}")

            # Clean up worktree so Windows TemporaryDirectory removal succeeds.
            subprocess.run(
                ["git", "worktree", "remove", "--force", str(wt_dir)],
                cwd=str(repo),
                capture_output=True,
                check=False,
            )

    def test_export_bot_mount_bundle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            res = export_bot_mount_bundle(tmp, host_name="openclaw", repo_root="D:/my/repo")
            self.assertEqual(res["schema"], MOUNT_BUNDLE_SCHEMA)
            self.assertEqual(len(res["written"]), 3)
            mcp_cfg = json.loads((Path(tmp) / "mcp.riglock.json").read_text(encoding="utf-8"))
            self.assertEqual(mcp_cfg["mcpServers"]["riglock"]["args"], ["mcp", "--repo", "D:/my/repo"])
            soul = (Path(tmp) / "SOUL.riglock.md").read_bytes()
            self.assertNotIn(b"\r\n", soul)


if __name__ == "__main__":
    unittest.main()
