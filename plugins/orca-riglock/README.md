# `orca-riglock`

First-party thin shell plugin for Orca `>=1.4.248` implementing **RigLock Stage 3 Step 3.2**.

## Thin-Shell Contract

`orca-riglock` contains **zero duplicated gate, risk, or acceptance policy logic**. It is a strictly read-only presentation and lifecycle shell that consumes:

- `riglock check --repo <repo> --spine python --read-only --format json` (`riglock-envelope-v1`; never writes `events.jsonl`, `failures.jsonl`, or `tree_index.json`)
- `riglock stats --repo <repo> --json` (`ledger_verified`, 4 verifiable KPIs)
- `riglock hotspots --repo <repo> --limit 5 --json` (`riglock-hotspots-v1`)
- `riglock pack list --repo <repo> --json` (Failure Packs / Shadow Gate mode)
- `riglock claim list --repo <repo> --json` (active repo/issue Scope Claims; read-only, never creates `state.db`)
- `riglock land list --repo <repo> --json` (single-writer merge queue entries; read-only, never creates `state.db`)
- Bounded read-only tails of `<state_root>/<repo>-<hash>/checks/events.jsonl` and `failures.jsonl` using Unicode-preserving `Path.resolve()` parity with `riglock/tasks/ledger.py`

All telemetry reads require exit code `0`. Gate checks verify the actual subprocess exit code against the canonical `riglock-envelope-v1` status map (`pass=0`, `fail/blocked=2`, `audit_required=3`, `error=1`). Unknown, inconsistent, signal-terminated, timed-out, or malformed responses fail closed to `UNMEASURED`.

Acceptance mode is projected strictly from `status === "audit_required"` or `data.oracle_direct === true` — never inferred from `data.risk`.

## Orca Plugin Surface (`orca-plugin.json`, `manifestVersion: 2`)

- **Execution**: `trusted-worker` (`src/worker.ts`) + buildless `ui: "components"` panel (`src/panel.tsx`).
- **1 Status-Bar Item** (`status`): updated via `statusBar.update` from `riglock-envelope-v1` (`PASS` / `FAIL` / `BLOCKED` / `AUDIT_REQUIRED` / `UNMEASURED`).
- **1 Right-Sidebar Panel with 4 Cards** (`riglock-panel`):
  1. **Gate & Acceptance State**: envelope status, coverage summary, canonical acceptance mode, separate risk label, `riglock land` badge, and Scope Claims badge.
  2. **4 Verifiable KPIs**: `ledger_verified`, first-pass rate, recurrence rate, gate catch rate, and median check latency.
  3. **Failure Ratchet & Hotspots Top 5**: `failures.jsonl` `needs_gate: true` alerts and `riglock hotspots --json` Top 5.
  4. **Gate Health & Shadow Incubator**: Failure Pack modes (`shadow` / `enforce`), `events.jsonl` tail summary, and `ledger_verified` integrity badge.
- **Events**: `workspace.changed`, `agent.status.changed`.
- **Commands**: `refresh`.

## Capabilities

| Capability | Purpose |
| --- | --- |
| `workspace:read` | Discover workspace path and subscribe to `workspace.changed` |
| `agent:read` | Subscribe to `agent.status.changed` to trigger read-only refresh on agent completion |

No network requests, no credential access, no repo or ledger writes, and zero external npm runtime dependencies. On Windows, npm `.cmd` shims are resolved to their backing `riglock.js` and invoked with `node` and `shell: false` (never through `cmd.exe`).

## Validation & Development

```sh
# Validate and render-check with the installed Orca CLI
orca plugin validate plugins/orca-riglock --json
orca plugin check plugins/orca-riglock --json

# Strict TypeScript typecheck & Node unit tests (from repo root)
npx tsc -p plugins/orca-riglock/tsconfig.json --noEmit
npx tsc -p plugins/orca-riglock/tsconfig.test.json --noEmit
npx tsc -p plugins/orca-riglock/tsconfig.test.json && node --test plugins/orca-riglock/dist/test-build/test/plugin.test.js

# Python wrapper (manifest, read-only check parity, Unicode/PED_TASK_STATE_ROOT parity, Orca validate/check, npm pack hygiene)
python -B -m unittest tests/test_orca_riglock_plugin.py -v
```
