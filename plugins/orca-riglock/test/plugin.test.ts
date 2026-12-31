import startWorker, { deactivate as stopWorker, type WorkerViewPayload } from "../src/worker.js";
import assert from "node:assert/strict";
import { existsSync, readFileSync, realpathSync } from "node:fs";
import { mkdir, mkdtemp, realpath, rm, symlink, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { delimiter, dirname, join, toNamespacedPath } from "node:path";
import { describe, it } from "node:test";
import {
  CMD_OPEN_PANEL,
  CMD_REFRESH,
  CMD_REFRESH_AND_OPEN,
  ENVELOPE_SCHEMA,
  HOTSPOTS_SCHEMA,
  PLUGIN_ID,
  RigLockCliClient,
  STATUS_CHIP_ID,
  SilentRefreshHook,
  activate,
  buildScrubbedEnv,
  deactivate,
  parseEnvelopeJson,
  readCheckTails,
  renderStatusChip,
  resolveChecksDir,
  resolveCliInvocation,
  type CommandExecResult,
  type CommandExecutor,
  type LifecycleEventName,
  type OrcaHostApi,
  type RightPanelCards,
  type StatusBarChipModel,
} from "../src/index.js";

const SAMPLE_HEAD = "a".repeat(40);

function makeEnvelope(overrides: Record<string, unknown> = {}): string {
  return JSON.stringify({
    schema_version: ENVELOPE_SCHEMA,
    status: "pass",
    head: SAMPLE_HEAD,
    timestamp: "2026-12-30T17:55:13Z",
    coverage: {
      invariants: "pass",
      static_quality_gate: "pass",
      mutation_probe: "skipped",
    },
    data: {
      risk: "fast",
      oracle_direct: true,
      hmac_verified: true,
      contract_capsule: {
        schema: "riglock-contract-capsule-v1",
        mutation: { status: "PASS" },
      },
    },
    violations: [],
    ...overrides,
  });
}

function makeOkResult(stdout: string, exitCode = 0): CommandExecResult {
  return {
    stdout,
    stderr: "",
    exitCode,
    timedOut: false,
    spawnError: null,
  };
}

function makeMockExecutor(routes: Record<string, CommandExecResult>): {
  exec: CommandExecutor;
  calls: { command: string; args: readonly string[] }[];
} {
  const calls: { command: string; args: readonly string[] }[] = [];
  const exec: CommandExecutor = async (command, args) => {
    calls.push({ command, args });
    const key = args[0] ?? "";
    const sub = args[1] ?? "";
    return (
      routes[`${key} ${sub}`] ??
      routes[key] ?? {
        stdout: "",
        stderr: `unmocked: ${args.join(" ")}`,
        exitCode: 1,
        timedOut: false,
        spawnError: null,
      }
    );
  };
  return { exec, calls };
}

describe("riglock-envelope-v1 parser", () => {
  it("parses all 5 canonical statuses accurately", () => {
    const cases: Array<[string, string, number, boolean]> = [
      ["pass", "PASS", 0, false],
      ["fail", "FAIL", 2, false],
      ["blocked", "BLOCKED", 2, false],
      ["audit_required", "AUDIT_REQUIRED", 3, false],
      ["error", "UNMEASURED", 1, true],
    ];
    for (const [rawStatus, expectedDisplay, expectedExit, expectedFailClosed] of cases) {
      const parsed = parseEnvelopeJson(
        makeEnvelope({
          status: rawStatus,
          data: rawStatus === "error" ? { error: "kernel boom" } : {},
        }),
      );
      assert.equal(parsed.ok, true);
      assert.equal(parsed.displayStatus, expectedDisplay);
      assert.equal(parsed.exitCode, expectedExit);
      assert.equal(parsed.failClosed, expectedFailClosed);
      if (rawStatus === "error") {
        assert.match(parsed.error ?? "", /kernel boom/);
      } else {
        assert.equal(parsed.error, null);
      }
    }
  });

  it("fails closed to UNMEASURED on malformed or invalid envelopes", () => {
    const badInputs = [
      "",
      "   ",
      "{not json",
      "[]",
      "null",
      JSON.stringify({ schema_version: "wrong-v0", status: "pass" }),
      makeEnvelope({ status: "green" }),
      makeEnvelope({ head: "not-a-sha" }),
      makeEnvelope({ timestamp: "" }),
      makeEnvelope({ coverage: { invariants: "unknown" } }),
      makeEnvelope({ data: "bad" }),
      makeEnvelope({ violations: "bad" }),
      makeEnvelope({ violations: ["not-an-object"] }),
    ];
    for (const raw of badInputs) {
      const parsed = parseEnvelopeJson(raw);
      assert.equal(parsed.ok, false, `expected failure for ${raw}`);
      assert.equal(parsed.displayStatus, "UNMEASURED");
      assert.equal(parsed.failClosed, true);
      assert.equal(parsed.envelope, null);
      assert.ok((parsed.error ?? "").length > 0);
    }
  });
});

describe("exit code enforcement", () => {
  it("fails closed when a real subprocess exits 7 after emitting a pass envelope and verified stats", async () => {
    const passJson = JSON.stringify(makeEnvelope({ status: "pass" }));
    const statsJson = JSON.stringify(
      JSON.stringify({
        window: "7d",
        ledger_verified: true,
        first_pass_rate: 1.0,
        recurrence_rate: 0.0,
        gate_catch_rate: 0.1,
        median_check_ms: 50,
      }),
    );
    const script =
      `const cmd = process.argv[1];` +
      `if (cmd === "check") process.stdout.write(${passJson});` +
      `else if (cmd === "stats") process.stdout.write(${statsJson});` +
      `else process.stdout.write("{}");` +
      `process.exit(7);`;
    const hook = new SilentRefreshHook({
      repoPath: tmpdir(),
      checksDir: join(tmpdir(), "nonexistent-exit7-dir"),
      cliCommand: process.execPath,
      cliPrefixArgs: ["-e", script],
      timeoutMs: 5000,
    });
    const { snapshot, chip, cards } = await hook.refresh();
    assert.equal(chip.status, "UNMEASURED");
    assert.equal(snapshot.check.ok, false);
    assert.equal(snapshot.check.failClosed, true);
    assert.match(snapshot.check.error ?? "", /exited 7/);
    assert.equal(snapshot.stats.ok, false);
    assert.equal(snapshot.stats.ledgerVerified, null);
    assert.equal(cards[1].integrityBadge.value, "UNMEASURED");
    assert.equal(snapshot.hotspots.ok, false);
    assert.equal(snapshot.packs.ok, false);
    assert.equal(snapshot.claims.ok, false);
    assert.equal(snapshot.land.ok, false);
  });

  it("rejects mismatched exit codes and signal termination while preserving canonical failures", async () => {
    const mismatches: Array<[string, number | null]> = [
      ["pass", 2],
      ["fail", 0],
      ["blocked", 7],
      ["audit_required", 0],
      ["pass", null],
    ];
    for (const [status, exitCode] of mismatches) {
      const client = new RigLockCliClient({
        exec: async () => ({
          stdout: makeEnvelope({ status }),
          stderr: "",
          exitCode,
          timedOut: false,
          spawnError: null,
        }),
      });
      const res = await client.check(tmpdir());
      assert.equal(res.ok, false, `expected mismatch failure for ${status}/${String(exitCode)}`);
      assert.equal(res.displayStatus, "UNMEASURED");
      assert.equal(res.failClosed, true);
    }

    const validCanonical: Array<[string, number, string]> = [
      ["pass", 0, "PASS"],
      ["fail", 2, "FAIL"],
      ["blocked", 2, "BLOCKED"],
      ["audit_required", 3, "AUDIT_REQUIRED"],
      ["error", 1, "UNMEASURED"],
    ];
    for (const [status, exitCode, expected] of validCanonical) {
      const client = new RigLockCliClient({
        exec: async () => makeOkResult(makeEnvelope({ status }), exitCode),
      });
      const res = await client.check(tmpdir());
      assert.equal(res.ok, true);
      assert.equal(res.displayStatus, expected);
    }
  });
});

describe("Windows CLI shim resolution", () => {
  it("resolves riglock.cmd to node + riglock.js without a shell and fails closed without a backing script", async () => {
    const root = await mkdtemp(join(tmpdir(), "orca-riglock-shim-"));
    try {
      const binDir = join(root, "node_modules", ".bin");
      const jsPath = join(root, "node_modules", "@wilson1030", "riglock", "bin", "riglock.js");
      await mkdir(binDir, { recursive: true });
      await mkdir(join(root, "node_modules", "@wilson1030", "riglock", "bin"), { recursive: true });
      await writeFile(jsPath, "// stub\n", "utf8");
      const cmdPath = join(binDir, "riglock.cmd");
      await writeFile(cmdPath, `@"%dp0%\\..\\@wilson1030\\riglock\\bin\\riglock.js" %*\r\n`, "utf8");

      const direct = resolveCliInvocation(cmdPath, [], {}, "win32");
      assert.equal(direct.command, process.execPath);
      assert.deepEqual(direct.prefixArgs, [jsPath]);
      assert.equal(direct.error, null);

      const fromPath = resolveCliInvocation("riglock", [], { PATH: binDir }, "win32");
      assert.equal(fromPath.command, process.execPath);
      assert.deepEqual(fromPath.prefixArgs, [jsPath]);

      const orphanDir = await mkdtemp(join(tmpdir(), "orca-riglock-orphan-"));
      try {
        const orphanCmd = join(orphanDir, "riglock.cmd");
        await writeFile(orphanCmd, "@echo boom\r\n", "utf8");
        const orphan = resolveCliInvocation(orphanCmd, [], { Path: orphanDir + delimiter }, "win32");
        assert.equal(orphan.command, null);
        assert.match(orphan.error ?? "", /without a shell/);
      } finally {
        await rm(orphanDir, { recursive: true, force: true });
      }
    } finally {
      await rm(root, { recursive: true, force: true });
    }
  });
});

describe("stateReader and environment scrubbing", () => {
  it("strips secret env vars while retaining safe keys, HMAC key file path, and PED_TASK_STATE_ROOT", () => {
    const env = buildScrubbedEnv({
      PATH: "/usr/bin",
      HOME: "/home/dev",
      GITHUB_TOKEN: "ghp_secret",
      GH_TOKEN: "gho_secret",
      NPM_TOKEN: "npm_secret",
      OPENAI_API_KEY: "sk-secret",
      MY_CUSTOM_SECRET: "nope",
      GIT_CONFIG_COUNT: "1",
      RIGLOCK_HMAC_KEY_FILE: "/safe/key.bin",
      RIGLOCK_TASK_STATE_ROOT: "/safe/state",
      PED_TASK_STATE_ROOT: "/legacy/state",
    });
    assert.equal(env.PATH, "/usr/bin");
    assert.equal(env.RIGLOCK_HMAC_KEY_FILE, "/safe/key.bin");
    assert.equal(env.RIGLOCK_TASK_STATE_ROOT, "/safe/state");
    assert.equal(env.PED_TASK_STATE_ROOT, "/legacy/state");
    assert.equal(env.PYTHONUTF8, "1");
    assert.equal(env.GITHUB_TOKEN, undefined);
    assert.equal(env.GH_TOKEN, undefined);
    assert.equal(env.NPM_TOKEN, undefined);
    assert.equal(env.OPENAI_API_KEY, undefined);
    assert.equal(env.MY_CUSTOM_SECRET, undefined);
    assert.equal(env.GIT_CONFIG_COUNT, undefined);
  });

  it("preserves Unicode alphanumerics in checks dir and supports legacy PED_TASK_STATE_ROOT", () => {
    const dir = resolveChecksDir("/tmp/café", {
      PED_TASK_STATE_ROOT: "/tmp/legacy-state",
    });
    assert.ok(dir.endsWith("checks"));
    assert.ok(dir.includes("café-"), `expected Unicode repo name in ${dir}`);
    assert.ok(dir.includes("legacy-state"));
  });

  it("reads events.jsonl and failures.jsonl tails safely with truncation and malformed lines", async () => {
    const dir = await mkdtemp(join(tmpdir(), "orca-riglock-tail-"));
    try {
      const eventLines = [
        JSON.stringify({
          prev_line_sha256: "0".repeat(64),
          change: "c1",
          passed: true,
          elapsed_ms: 42,
          timestamp: 1000,
          failures: [],
          override: false,
          preview: false,
        }),
        "{broken-json",
        JSON.stringify({
          prev_line_sha256: "1".repeat(64),
          change: "c2",
          passed: false,
          elapsed_ms: 120,
          timestamp: 1001,
          failures: [{ id: "2-1" }],
          override: true,
          preview: false,
        }),
      ];
      const failureLines = [
        JSON.stringify({
          id: "1-1",
          mode_id: "pre-commit",
          check_id: "staged",
          violation_code: "COMMENT_NOISE",
          needs_gate: false,
          file: "a.py",
          example: "# loop over items",
        }),
        JSON.stringify({
          id: "2-1",
          mode_id: "pre-commit",
          check_id: "staged",
          violation_code: "COMMENT_NOISE",
          needs_gate: true,
          file: "b.py",
          example: "# increment counter",
        }),
      ];
      await writeFile(join(dir, "events.jsonl"), `${eventLines.join("\n")}\n`, "utf8");
      await writeFile(join(dir, "failures.jsonl"), `${failureLines.join("\n")}\n`, "utf8");

      const full = await readCheckTails("/unused", { checksDir: dir });
      assert.equal(full.events.exists, true);
      assert.equal(full.events.entries.length, 2);
      assert.equal(full.events.malformedLines, 1);
      assert.equal(full.failures.entries.length, 2);
      assert.equal(full.failures.entries[1]?.needsGate, true);

      const truncated = await readCheckTails("/unused", {
        checksDir: dir,
        maxBytes: 220,
      });
      assert.equal(truncated.events.truncated, true);
      assert.equal(truncated.events.entries.length, 1);
      assert.equal(truncated.events.entries[0]?.change, "c2");

      const missing = await readCheckTails("/unused", {
        checksDir: join(dir, "does-not-exist"),
      });
      assert.equal(missing.events.exists, false);
      assert.equal(missing.events.error, null);
      assert.equal(missing.failures.exists, false);
    } finally {
      await rm(dir, { recursive: true, force: true });
    }
  });
});

describe("statusChip and 4 right-panel cards", () => {
  it("renders status chip for all 5 statuses with ANSI sanitization and actions", () => {
    const failEnv = parseEnvelopeJson(
      makeEnvelope({
        status: "fail",
        violations: [{ rule_id: "R1", file: "x.py", message: "\x1b[31mBad\x1b[0m" }],
      }),
    );
    const chip = renderStatusChip(failEnv);
    assert.equal(chip.id, STATUS_CHIP_ID);
    assert.equal(chip.status, "FAIL");
    assert.equal(chip.tone, "danger");
    assert.equal(chip.text, "RigLock: FAIL (1)");
    assert.equal(chip.headShort, "aaaaaaa");
    assert.equal(chip.primaryAction.commandId, CMD_REFRESH_AND_OPEN);
    assert.deepEqual(
      chip.secondaryActions.map((a) => a.commandId),
      [CMD_REFRESH, CMD_OPEN_PANEL],
    );

    const unmeasured = renderStatusChip(parseEnvelopeJson("{bad"));
    assert.equal(unmeasured.status, "UNMEASURED");
    assert.equal(unmeasured.tone, "muted");
    assert.match(unmeasured.tooltip, /Malformed/);
  });

  it("never derives acceptance mode from data.risk alone", async () => {
    for (const risk of ["standard", "high"]) {
      const { exec } = makeMockExecutor({
        check: makeOkResult(makeEnvelope({ status: "pass", data: { risk } }), 0),
        stats: makeOkResult(JSON.stringify({ ledger_verified: true })),
        hotspots: makeOkResult(
          JSON.stringify({ schema: HOTSPOTS_SCHEMA, commits_analyzed: 0, hotspots: [] }),
        ),
        "pack list": makeOkResult(JSON.stringify({ packs: [] })),
        "claim list": makeOkResult(JSON.stringify({ claims: [] })),
        "land list": makeOkResult(JSON.stringify({ entries: [] })),
      });
      const hook = new SilentRefreshHook({
        repoPath: tmpdir(),
        checksDir: join(tmpdir(), "nonexistent-risk-dir"),
        exec,
      });
      const { cards } = await hook.refresh();
      assert.equal(cards[0].acceptance.mode, "unmeasured");
      assert.equal(cards[0].acceptance.risk, risk);
    }
  });

  it("renders all 4 cards with KPIs, Top 5 hotspots cap, needs_gate alerts, and pack modes", async () => {
    const hotspots = Array.from({ length: 7 }, (_, i) => ({
      path: `src/file${i}.ts`,
      commits: 10 - i,
      added_lines: 50,
      deleted_lines: 10,
      churn_lines: 60,
      fix_commits: 2,
      risk_score: 90 - i * 5,
    }));

    const { exec, calls } = makeMockExecutor({
      check: makeOkResult(
        makeEnvelope({
          status: "audit_required",
          data: {
            risk: "high",
            oracle_direct: false,
            hmac_verified: true,
            contract_capsule: { mutation: { status: "UNMEASURED" } },
          },
          violations: [
            { rule_id: "AUDIT_NEEDED", file: "riglock/cli.py", message: "\x1b[33mCheck\x1b[0m" },
          ],
        }),
        3,
      ),
      stats: makeOkResult(
        JSON.stringify({
          window: "7d",
          generated_at: "2026-12-30T17:55:00Z",
          ledger_verified: true,
          first_pass_rate: 0.85,
          recurrence_rate: 0.05,
          gate_catch_rate: 0.25,
          median_check_ms: 148.4,
        }),
      ),
      hotspots: makeOkResult(
        JSON.stringify({
          status: "pass",
          schema: HOTSPOTS_SCHEMA,
          commits_analyzed: 50,
          hotspots,
        }),
      ),
      "pack list": makeOkResult(
        JSON.stringify({
          status: "pass",
          packs: [
            {
              pack_id: "python-pytest",
              title: "Python",
              description: "Py rules",
              default_mode: "shadow",
              mode: "enforce",
              rules: [{ rule_id: "PY_1" }, { rule_id: "PY_2" }],
            },
            {
              pack_id: "ts-react",
              title: "TS",
              description: "TS rules",
              default_mode: "shadow",
              mode: "shadow",
              rules: [{ rule_id: "TS_1" }],
            },
          ],
        }),
      ),
      "claim list": makeOkResult(
        JSON.stringify({
          status: "ok",
          claims: [
            {
              claim_id: "clm-1",
              owner: "alice",
              issue_or_pr: "#42",
              paths: ["plugins/orca-riglock/**"],
              acquired_at: 100,
              expires_at: 9999999999,
              status: "active",
            },
          ],
        }),
      ),
      "land list": makeOkResult(
        JSON.stringify({
          status: "ok",
          entries: [
            {
              seq: 1,
              entry_id: "land-abc123",
              candidate_ref: "feat/a",
              target_branch: "main",
              owner: "alice",
              issue_or_pr: "#42",
              status: "queued",
              updated_at: 200,
            },
          ],
        }),
      ),
    });

    const dir = await mkdtemp(join(tmpdir(), "orca-riglock-cards-"));
    try {
      await writeFile(
        join(dir, "events.jsonl"),
        `${JSON.stringify({
          prev_line_sha256: "0".repeat(64),
          change: "c1",
          passed: true,
          elapsed_ms: 95,
          timestamp: 1000,
          failures: [],
          override: false,
          preview: false,
        })}\n`,
        "utf8",
      );
      await writeFile(
        join(dir, "failures.jsonl"),
        `${JSON.stringify({
          id: "2-1",
          mode_id: "pre-commit",
          check_id: "staged",
          violation_code: "WIN_HARDCODED_VENV_EXE",
          needs_gate: true,
          file: "foo.py",
          example: ".venv/Scripts/python.exe",
        })}\n`,
        "utf8",
      );

      const hook = new SilentRefreshHook({
        repoPath: dir,
        checksDir: dir,
        exec,
      });
      const { chip, cards } = await hook.refresh();

      const checkCall = calls.find((c) => c.args[0] === "check");
      assert.ok(checkCall);
      assert.deepEqual(checkCall.args, [
        "check",
        "--repo",
        dir,
        "--spine",
        "python",
        "--read-only",
        "--format",
        "json",
      ]);

      assert.equal(chip.status, "AUDIT_REQUIRED");
      assert.equal(cards.length, 4);

      const [card1, card2, card3, card4] = cards;
      assert.equal(card1.id, "gate-acceptance");
      assert.equal(card1.status, "AUDIT_REQUIRED");
      assert.equal(card1.acceptance.mode, "independent_audit");
      assert.equal(card1.acceptance.capsulePresent, true);
      assert.equal(card1.acceptance.capsuleMutationStatus, "UNMEASURED");
      assert.equal(card1.landBadge.queued, 1);
      assert.equal(card1.landBadge.latestEntryId, "land-abc123");
      assert.equal(card1.claimBadge.activeCount, 1);
      assert.equal(card1.violations[0]?.message, "Check");

      assert.equal(card2.id, "kpis");
      assert.equal(card2.integrityBadge.value, "VERIFIED");
      assert.equal(card2.metrics[0]?.formatted, "85.0%");
      assert.equal(card2.metrics[1]?.formatted, "5.0%");
      assert.equal(card2.metrics[2]?.formatted, "25.0%");
      assert.equal(card2.metrics[3]?.formatted, "148 ms");

      assert.equal(card3.id, "ratchet-hotspots");
      assert.equal(card3.needsGateCount, 1);
      assert.equal(card3.alerts[0]?.violationCode, "WIN_HARDCODED_VENV_EXE");
      assert.equal(card3.hotspots.length, 5);
      assert.equal(card3.commitsAnalyzed, 50);

      assert.equal(card4.id, "gate-health");
      assert.equal(card4.integrityBadge.value, "VERIFIED");
      assert.equal(card4.enforceCount, 1);
      assert.equal(card4.shadowCount, 1);
      assert.equal(card4.eventHealth.passed, 1);
      assert.equal(card4.eventHealth.lastElapsedMs, 95);
    } finally {
      await rm(dir, { recursive: true, force: true });
    }
  });
});

describe("silent lifecycle hook and plugin activation", () => {
  it("fails closed on real subprocess timeout without blocking", async () => {
    const client = new RigLockCliClient({
      cliCommand: process.execPath,
      cliPrefixArgs: ["-e", "setTimeout(() => {}, 5000); //"],
      timeoutMs: 80,
    });
    const res = await client.check(tmpdir());
    assert.equal(res.ok, false);
    assert.equal(res.displayStatus, "UNMEASURED");
    assert.equal(res.failClosed, true);
    assert.match(res.error ?? "", /timed out/);
  });

  it("terminates descendant holding stdio open and settles within bounded cleanup", async () => {
    const tempDir = await mkdtemp(join(tmpdir(), "orca-riglock-desc-"));
    const pidFile = join(tempDir, "child.pid");
    let childPid: number | null = null;
    try {
      const parentScript = [
        "const { spawn } = require('node:child_process');",
        "const fs = require('node:fs');",
        "const child = spawn(process.execPath, ['-e', 'setTimeout(() => {}, 5000)'], { stdio: 'inherit' });",
        `fs.writeFileSync(${JSON.stringify(pidFile)}, String(child.pid), 'utf8');`,
        "setTimeout(() => {}, 5000);",
      ].join(" ");
      const started = Date.now();
      const client = new RigLockCliClient({
        cliCommand: process.execPath,
        cliPrefixArgs: ["-e", parentScript],
        timeoutMs: 1000,
      });
      const res = await client.check(tmpdir());
      const elapsedMs = Date.now() - started;
      assert.equal(res.ok, false);
      assert.equal(res.displayStatus, "UNMEASURED");
      assert.equal(res.failClosed, true);
      assert.match(res.error ?? "", /timed out/);
      assert.ok(elapsedMs < 1500, `expected bounded timeout cleanup, got ${elapsedMs}ms`);

      assert.ok(existsSync(pidFile), "expected descendant PID file to be written before timeout");
      childPid = Number(readFileSync(pidFile, "utf8").trim());
      assert.ok(Number.isInteger(childPid) && childPid > 0, `invalid descendant PID: ${childPid}`);

      const isAlive = (pid: number): boolean => {
        try {
          process.kill(pid, 0);
          return true;
        } catch (err) {
          return (err as NodeJS.ErrnoException).code === "EPERM";
        }
      };

      const deadline = Date.now() + 1000;
      while (isAlive(childPid) && Date.now() < deadline) {
        await new Promise((r) => setTimeout(r, 25));
      }
      assert.equal(isAlive(childPid), false, `descendant PID ${childPid} was still alive after timeout`);
    } finally {
      if (childPid !== null && childPid > 0) {
        try {
          process.kill(childPid, "SIGKILL");
        } catch {
          // Descendant already terminated.
        }
      }
      await rm(tempDir, { recursive: true, force: true });
    }
  });

  it("coalesces overlapping refreshes and wires activate/deactivate commands", async () => {
    let checkCalls = 0;
    const exec: CommandExecutor = async (_cmd, args) => {
      if (args[0] === "check") {
        checkCalls += 1;
        await new Promise((r) => setTimeout(r, 20));
        return makeOkResult(makeEnvelope());
      }
      if (args[0] === "stats") {
        return makeOkResult(JSON.stringify({ ledger_verified: false }));
      }
      if (args[0] === "hotspots") {
        return makeOkResult(
          JSON.stringify({ schema: HOTSPOTS_SCHEMA, commits_analyzed: 0, hotspots: [] }),
        );
      }
      if (args[0] === "pack") return makeOkResult(JSON.stringify({ packs: [] }));
      if (args[0] === "claim") return makeOkResult(JSON.stringify({ claims: [] }));
      if (args[0] === "land") return makeOkResult(JSON.stringify({ entries: [] }));
      return makeOkResult("{}");
    };

    const commands = new Map<string, () => void | Promise<void>>();
    const lifecycle = new Map<LifecycleEventName, () => void | Promise<void>>();
    let lastChip: StatusBarChipModel | null = null;
    let lastCards: RightPanelCards | null = null;
    let panelOpened = 0;

    const host: OrcaHostApi = {
      workspacePath: tmpdir(),
      updateStatusBarChip: (chip) => {
        lastChip = chip;
      },
      updateRightPanelCards: (cards) => {
        lastCards = cards;
      },
      openRightPanel: () => {
        panelOpened += 1;
      },
      registerCommand: (id, handler) => {
        commands.set(id, handler);
      },
      onLifecycleEvent: (event, handler) => {
        lifecycle.set(event, handler);
      },
    };

    const plugin = activate(host, {
      exec,
      checksDir: join(tmpdir(), "nonexistent-orca-riglock-dir"),
      refreshOnActivate: false,
    });
    assert.equal(plugin.id, PLUGIN_ID);
    assert.equal(commands.has(CMD_REFRESH), true);
    assert.equal(commands.has(CMD_OPEN_PANEL), true);
    assert.equal(commands.has(CMD_REFRESH_AND_OPEN), true);
    assert.equal(lifecycle.has("git.indexChanged"), true);

    await Promise.all([plugin.refresh(), plugin.refresh()]);
    assert.equal(checkCalls, 2);
    assert.ok(lastChip);
    assert.equal((lastChip as StatusBarChipModel).status, "PASS");
    assert.ok(lastCards);
    assert.equal((lastCards as RightPanelCards)[1].integrityBadge.value, "UNVERIFIED");

    await commands.get(CMD_REFRESH_AND_OPEN)?.();
    assert.equal(panelOpened, 1);

    deactivate(plugin);
  });
});

// CHANGED Exercise the actual manifest worker, including late workspace.list replies.
it("discards stale focus lookups and clears the previous PASS on missing focus", async (t) => {
  const paths = [join(tmpdir(), "a"), join(tmpdir(), "b")];
  const workspaces = paths.map((path, i) => ({ id: String(i), path }));
  const handlers = new Map<string, (input: unknown) => unknown>();
  const register = (key: string, fn: (input: unknown) => unknown) => {
    handlers.set(key, fn);
    return { dispose() {} };
  };
  let resume!: (result: unknown) => void;
  let delayed = false;
  t.mock.method(SilentRefreshHook.prototype, "refresh", async function (this: { repoPath: string; onUpdate: (...args: unknown[]) => void }) {
    const status = this.repoPath === paths[0] ? "pass" : "fail";
    const chip = renderStatusChip(parseEnvelopeJson(makeEnvelope({ status })));
    const snapshot = { refreshedAt: "" };
    this.onUpdate(chip, [], snapshot);
    return { chip, cards: [], snapshot };
  });
  startWorker({
    host: {
      has: (key) => key === "workspace.list",
      call: async () => delayed ? new Promise((resolve) => { resume = resolve; }) : { workspaces },
    },
    panels: { handle: register, post() {} },
    events: { on: register },
    commands: { register },
    log() {},
  });
  t.after(stopWorker);
  const refresh = async () => (await handlers.get("riglock.refresh")!(null)) as WorkerViewPayload;
  const focus = (workspaceId: string) => handlers.get("workspace.changed")!({ context: { workspaceId } });
  const initial = await handlers.get("riglock.getState")!(null) as WorkerViewPayload;
  assert.equal(initial.chip.status, "UNMEASURED");
  focus("0");
  assert.equal((await refresh()).chip.status, "PASS");
  delayed = true;
  const stale = refresh();
  delayed = false;
  focus("1");
  assert.equal((await refresh()).chip.status, "FAIL");
  resume({ workspaces });
  assert.equal((await stale).chip.status, "FAIL");
  focus("missing");
  assert.equal((await refresh()).chip.status, "UNMEASURED");
  handlers.get("workspace.changed")!({ context: null });
  assert.equal((await refresh()).chip.status, "UNMEASURED");
});

it("expands home and preserves repository-relative custom state roots", async () => {
  const root = await realpath(await mkdtemp(join(tmpdir(), "state-root-")));
  try {
    const env = { HOME: root, USERPROFILE: root, PED_TASK_STATE_ROOT: "~/legacy" };
    assert.equal(dirname(dirname(resolveChecksDir(root, env))), join(root, "legacy"));
    for (const value of ["local-state", "   ", " spaced"]) {
      const expected = process.platform === "win32" ? value.trimEnd() : value;
      const checks = resolveChecksDir(root, { ...env, RIGLOCK_TASK_STATE_ROOT: value });
      assert.equal(dirname(dirname(checks)), join(root, expected));
    }
  } finally {
    await rm(root, { recursive: true, force: true });
  }
});

// CHANGED A passing first row must never supply an absent focus.
it("keeps panel and command neutral before focus and after a null focus event", async (t) => {
  const handlers = new Map<string, (input: unknown) => unknown>();
  const register = (key: string, fn: (input: unknown) => unknown) => {
    handlers.set(key, fn);
    return { dispose() {} };
  };
  const calls: string[] = [];
  const posts: string[] = [];
  startWorker({
    host: {
      has: () => true,
      call: async (method, params) => {
        calls.push(method);
        if (method === "statusBar.update") posts.push((params as { text: string }).text);
        return method === "workspace.list" ? { workspaces: [{ id: "0", path: tmpdir() }] } : null;
      },
    },
    panels: { handle: register, post: (_, value) => posts.push((value as WorkerViewPayload).chip.text) },
    events: { on: register },
    commands: { register },
    log() {},
  });
  t.after(stopWorker);
  const manual = await handlers.get("riglock.refresh")!(null) as WorkerViewPayload;
  assert.equal(manual.chip.status, "UNMEASURED");
  handlers.get("workspace.changed")!({ context: null });
  assert.match(String(await handlers.get("refresh")!(null)), /UNMEASURED/);
  assert.ok(!calls.includes("workspace.list"));
  assert.ok(posts.length > 0 && posts.every((text) => text.includes("UNMEASURED")));
});

if (process.platform === "win32") {
  it("matches Windows named-home expansion and rejects ambiguous sibling profiles", () => {
    const repo = realpathSync.native(tmpdir());
    const profile = join(repo, "FixtureUser");
    const env = { USERNAME: "FixtureUser", USERPROFILE: profile };
    const root = (value: string, home = profile) => dirname(dirname(resolveChecksDir(repo, {
      ...env, USERPROFILE: home, RIGLOCK_TASK_STATE_ROOT: value,
    })));
    assert.equal(root("~FixtureUser/state"), join(profile, "state"));
    assert.equal(root("~FixtureUser\\state", repo), join(repo, "state"));
    assert.equal(root("~Sibling/state"), join(repo, "Sibling", "state"));
    assert.throws(() => root("~Sibling/state", join(repo, "CustomProfile")), /home directory/);
  });

  // CHANGED Exercise plain scrubbed objects, where Windows key lookup is not automatic.
  it("resolves profile variables and drive-qualified fallback like ntpath", () => {
    const repo = realpathSync.native(tmpdir());
    const home = join(repo, "FixtureUser");
    const custom = join(repo, "CustomProfile");
    const current = "~FixtureUser/state";
    const root = (env: NodeJS.ProcessEnv, value = current) => dirname(dirname(resolveChecksDir(repo,
      buildScrubbedEnv({ RIGLOCK_TASK_STATE_ROOT: value, ...env }))));
    const profile = { USERPROFILE: home, USERNAME: "FixtureUser" };
    assert.equal(root(profile, "~"), home);
    assert.equal(root({ ...profile, RIGLOCK_TASK_STATE_ROOT: undefined }), join(home, ".riglock_tasks"));
    assert.equal(root({ userprofile: home, USERNAME: "FixtureUser" }), join(home, "state"));
    assert.equal(root({ USERPROFILE: custom, username: "FixtureUser" }), join(custom, "state"));
    for (const HOMEPATH of [home.slice(2), home]) {
      assert.equal(root({ HOMEDRIVE: home.slice(0, 2), HOMEPATH, USERNAME: "FixtureUser" }), join(home, "state"));
    }
    assert.throws(() => root({ USERNAME: "FixtureUser" }), /Could not determine home directory/);
    for (const sep of ["/", "\\"]) {
      assert.throws(() => root({ ...profile, USERPROFILE: home + sep }, "~Sibling/state"), /home directory/);
    }
  });

  it("reads the core event through dot-prefixed home roots and keeps relative roots local", async () => {
    const base = await realpath(await mkdtemp(join(tmpdir(), "root-parity-")));
    try {
      const repo = join(base, "café-repo");
      const home = join(base, "FixtureUser");
      const state = join(home, "state");
      await mkdir(repo);
      const checks = resolveChecksDir(repo, { RIGLOCK_TASK_STATE_ROOT: state });
      await mkdir(checks, { recursive: true });
      await writeFile(join(checks, "events.jsonl"), '{"passed":true,"elapsed_ms":12,"timestamp":1}\n');
      const profile = { USERPROFILE: home, USERNAME: "FixtureUser" };
      for (const value of ["~fixtureuser/state", "./~FixtureUser/state", ".\\.\\~FixtureUser\\state", "~FixtureUser/state "]) {
        const env = buildScrubbedEnv({ ...profile, RIGLOCK_TASK_STATE_ROOT: value });
        assert.equal(resolveChecksDir(repo, env), checks);
        const tail = await readCheckTails(repo, { env });
        assert.equal(tail.events.path, join(checks, "events.jsonl"));
        assert.equal(tail.events.entries.length, 1);
      }
      assert.equal(resolveChecksDir(repo, { ...profile, ped_task_state_root: "./~/state" }), checks);
      await symlink(state, join(repo, "alias"), "junction");
      for (const [input, expected] of [
        ["alias/../state", "state"], ["x/../~FixtureUser/state", "~FixtureUser/state"], ["missing ", "missing "],
      ] as const) {
        const actual = resolveChecksDir(repo, { ...profile, RIGLOCK_TASK_STATE_ROOT: input });
        assert.equal(dirname(dirname(actual)), join(repo, expected));
      }
    } finally {
      await rm(base, { recursive: true, force: true });
    }
  });

  // CHANGED Resolve Win32 aliases on existing ancestors without rewriting missing names.
  it("reads events through space and dot aliases of a directory or junction", async () => {
    const base = await realpath(await mkdtemp(join(tmpdir(), "state-alias-")));
    try {
      const repo = join(base, "repo");
      const ordinary = join(repo, "Existing");
      const target = join(base, "Target");
      await mkdir(ordinary, { recursive: true });
      await mkdir(target);
      await symlink(target, join(repo, "Link"), "junction");
      for (const [alias, directory] of [["Existing", ordinary], ["Link", target]] as const) {
        const checks = resolveChecksDir(repo, { RIGLOCK_TASK_STATE_ROOT: join(directory, "Child") });
        const before = resolveChecksDir(repo, { RIGLOCK_TASK_STATE_ROOT: alias + " /Child" });
        assert.equal(before, toNamespacedPath(checks));
        await mkdir(checks, { recursive: true });
        await writeFile(join(checks, "events.jsonl"), '{"passed":true,"elapsed_ms":71,"timestamp":19}\n');
        for (const suffix of [" ", "."]) {
          const env = { RIGLOCK_TASK_STATE_ROOT: alias + suffix + "/Child" };
          assert.equal(resolveChecksDir(repo, env), checks);
          const tail = await readCheckTails(repo, { env });
          assert.equal(tail.events.path, join(checks, "events.jsonl"));
          assert.equal(tail.events.entries.length, 1);
          const missing = resolveChecksDir(repo, { RIGLOCK_TASK_STATE_ROOT: "Missing" + suffix + "/Child" });
          assert.equal(dirname(dirname(missing)), join(repo, "Missing" + suffix, "Child"));
        }
      }
    } finally {
      await rm(base, { recursive: true, force: true });
    }
  });
}
