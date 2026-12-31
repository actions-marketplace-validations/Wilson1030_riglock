# Changelog

## 0.6.0

- Dual-mode Orchestrator Bridge SPI and 3-level zero-config host self-discovery in `riglock/bridge.py`, with Mode A allowlisted drivers (`orca`, `official_api`, loopback `ollama`), Mode B `riglock-bridge-packet-v1` dispatch packets (`riglock bridge packet`), and portable Bot mount bundles (`riglock bridge bundle`).
- Async zero-dependency stdio JSON-RPC 2.0 MCP server in `riglock/tasks/mcp_server.py` expanded to 8 tools (`acquire_scope`, `get_sliced_context`, `verify_change`, `record_invariant`, `riglock_register_host`, `riglock_set_tier`, `riglock_claim_scope`, `riglock_land_check`).
- Repo/issue-level Scope Claim registry (`riglock/tasks/claims.py`, `riglock claim`) with glob/prefix and symbol-graph `impact_closure` conflict detection, and 0-token single-writer merge queue (`riglock/tasks/lander.py`, `riglock land`) with isolated replay, exact-tree gating, guarded CAS updates, and owner bounce/retry.
- First-party zero-runtime-dependency thin-shell Orca plugin under `plugins/orca-riglock` (`manifestVersion: 2`, PR #39, incorporating Stage 3 Step 3.1 / PR #38 work).
- Avoid false `needs_registration: true` / registration hints in `mcp_server._discover_host` when `state.db` is locked (`sqlite3.OperationalError` / `LeaseContentionError`), returning `profile_status: "unavailable"` and `profile_lookup_degraded: true` so existing host profiles and custom tier overrides are not overwritten.
- Reliability and guardrail fixes from PRs #34–#37: fail-closed `verify_change` regression proofs and explicit runner contracts (`#34`), fail-closed `auto_update=False` wizard alignment and corrupt-state guards (`#35`), Shadow Gate root-commit and NUL-delimited path parsing (`#36`), and Failure Pack enforcement in `check`, `pre-commit`, and `static_quality_gate` (`#37`).
- Sync built-in 8-tier solver defaults in `riglock/solver.py` (OpenAI heavy slot `gpt-6.3-astra`, Gemini balanced `TIER_CORE` heavy slot, and updated tier efforts) while keeping `TIER_RESEARCH_EXTERNAL` on Grok.
- Replace hardcoded model names and legacy version tags in `assets/wizard.png`, `assets/wizard-light.png`, `assets/demo-poster.png`, `assets/demo.mp4`, `docs/ARCHITECTURE.md`, and `docs/INSTALL.md` with role/provider-neutral tier abstractions, and refresh `README.md` and `README.zh-CN.md` for Stage 3 architecture with dark/light routing image parity.

## 0.5.1

- Forward `pack`, `hotspots`, `policy`, and `detect` subcommands in the Node CLI wrapper (`src/index.ts`, `src/python.ts`, PR #33 by `@y0ungsavage`).
- Stream `pack` and `hotspots` via inherited stdio to avoid `ENOBUFS` on large JSON reports.
- Preserve `RIGLOCK_HMAC_KEY_FILE` / `PED_HMAC_KEY_FILE` overrides for `policy authorize` and secret-free API-key presence detection for `detect`.
- Escape `%` in `pack --help` (`FP == 0%%`) so help output renders cleanly (`riglock/cli.py`).
- Add Node CLI parity tests in `tests/test_node_cli_parity.py`.

## 0.5.0

- Pre-Write Contract Capsule in `riglock/tasks/contract_capsule.py` for Oracle-Direct proof chains.
- Shadow Gate historical replay incubator in `riglock/tasks/shadow_gate.py` with four built-in Failure Packs in `riglock/tasks/failure_packs.py`.
- Zero-token Project DNA cold-start in `riglock/tasks/project_dna.py`, `riglock hotspots`, and a 3-layer progressive CLI layout in `riglock/cli.py`.
- Orthogonal dispatch policy in `riglock/dispatch_policy.py` with 429 cooldown circuit breaker, KV-cache prefix alignment, and vendor-neutral `handoff_capsule.json` export.
- Fail-closed `auto_update=False` default in `riglock/selfupdate.py` and `riglock/updater.py`, with Stage 2 coverage in `tests/test_stage2.py`.

## 0.4.0

- Sub-second incremental checks via `riglock/harnesses/symbol_graph.py` and `riglock/harnesses/tree_index.py`, reusing unchanged check results with an index generation guard and pinned staged paths/blobs.
- Three-state mutation testing in `riglock/harnesses/mutation_probe.py` with isolated probes and discovered mutation target verification, plus `check --fix` for removing staged Python narration comments and rechecking.
- Hash-chained signed event ledger in `riglock/events.py` (`events.jsonl`), exposed via `riglock stats --json`.
- `riglock invariant draft --from-failure` command to draft invariants from recorded failures.
- Slimmed worker prompts in `riglock/tasks/prompt.py` and added cross-OS adversarial coverage in `tests/test_stage1.py`.

## 0.3.3

- CI runs strict mypy across the full Python repository, including scripts and tests.
- Doctor reports missing ruff, mypy, pytest and tsc with installation commands. Missing optional tools are marked as skipped. Policy-required tools fail doctor and the gate when missing.
- RigLock still runs on the Python standard library.
