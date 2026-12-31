import { spawn } from "node:child_process";
import { accessSync, constants, existsSync, readFileSync, statSync } from "node:fs";
import { delimiter, dirname, extname, isAbsolute, join, resolve } from "node:path";
import {
  exitCodeForStatus,
  isRecord,
  parseEnvelopeJson,
  sanitizeText,
  unmeasuredEnvelopeResult,
} from "./envelope.js";
import { buildScrubbedEnv } from "./stateReader.js";
import {
  HOTSPOTS_SCHEMA,
  type ClaimsSnapshot,
  type CommandExecOptions,
  type CommandExecResult,
  type CommandExecutor,
  type FailurePackItem,
  type HotspotItem,
  type HotspotsSnapshot,
  type LandQueueEntry,
  type LandQueueSnapshot,
  type PacksSnapshot,
  type ParsedEnvelopeResult,
  type RigLockStatsSnapshot,
  type ScopeClaimItem,
} from "./types.js";

export const DEFAULT_TIMEOUT_MS = 5000;
export const DEFAULT_MAX_OUTPUT_BYTES = 2 * 1024 * 1024;
const TIMEOUT_CLEANUP_GRACE_MS = 150;

export interface CliClientOptions {
  readonly cliCommand?: string;
  readonly cliPrefixArgs?: readonly string[];
  readonly timeoutMs?: number;
  readonly maxOutputBytes?: number;
  readonly env?: NodeJS.ProcessEnv;
  readonly exec?: CommandExecutor;
}

function terminateProcessTree(pid: number | undefined): void {
  if (pid === undefined || pid <= 0) {
    return;
  }
  if (process.platform === "win32") {
    try {
      const killer = spawn("taskkill", ["/PID", String(pid), "/T", "/F"], {
        stdio: "ignore",
        shell: false,
        windowsHide: true,
      });
      killer.on("error", () => undefined);
      killer.unref();
    } catch {
      // Ignore concurrent process exit.
    }
    return;
  }
  try {
    process.kill(-pid, "SIGKILL");
  } catch {
    // Process group may already have exited or not exist.
  }
}

export const defaultCommandExecutor: CommandExecutor = (
  command: string,
  args: readonly string[],
  options: CommandExecOptions,
): Promise<CommandExecResult> =>
  new Promise((resolvePromise) => {
    let stdout = "";
    let stderr = "";
    let outBytes = 0;
    let errBytes = 0;
    let settled = false;
    let timedOut = false;
    let cleanupTimer: ReturnType<typeof setTimeout> | undefined;

    const finish = (result: CommandExecResult): void => {
      if (settled) {
        return;
      }
      settled = true;
      if (timer !== undefined) {
        clearTimeout(timer);
      }
      if (cleanupTimer !== undefined) {
        clearTimeout(cleanupTimer);
      }
      if (options.signal) {
        options.signal.removeEventListener("abort", onAbort);
      }
      resolvePromise(result);
    };

    const child = spawn(command, [...args], {
      cwd: options.cwd,
      env: options.env ?? buildScrubbedEnv(),
      stdio: ["ignore", "pipe", "pipe"],
      shell: false,
      windowsHide: true,
      detached: process.platform !== "win32",
    });

    const killChild = (): void => {
      if (settled || cleanupTimer !== undefined) {
        return;
      }
      terminateProcessTree(child.pid);
      if (!child.killed) {
        try {
          child.kill("SIGKILL");
        } catch {
          // Process may have exited concurrently.
        }
      }
      cleanupTimer = setTimeout(() => {
        child.stdout?.destroy();
        child.stderr?.destroy();
        child.unref();
        finish({
          stdout,
          stderr,
          exitCode: null,
          timedOut: true,
          spawnError: null,
        });
      }, TIMEOUT_CLEANUP_GRACE_MS);
      cleanupTimer.unref();
    };

    const onAbort = (): void => {
      timedOut = true;
      killChild();
    };

    const timer =
      options.timeoutMs > 0
        ? setTimeout(() => {
            timedOut = true;
            killChild();
          }, options.timeoutMs)
        : undefined;

    if (options.signal) {
      if (options.signal.aborted) {
        onAbort();
      } else {
        options.signal.addEventListener("abort", onAbort, { once: true });
      }
    }

    child.stdout?.on("data", (chunk: Buffer) => {
      if (outBytes >= options.maxOutputBytes) {
        return;
      }
      const remaining = options.maxOutputBytes - outBytes;
      const slice = chunk.length > remaining ? chunk.subarray(0, remaining) : chunk;
      outBytes += slice.length;
      stdout += slice.toString("utf8");
    });

    child.stderr?.on("data", (chunk: Buffer) => {
      if (errBytes >= options.maxOutputBytes) {
        return;
      }
      const remaining = options.maxOutputBytes - errBytes;
      const slice = chunk.length > remaining ? chunk.subarray(0, remaining) : chunk;
      errBytes += slice.length;
      stderr += slice.toString("utf8");
    });

    child.on("error", (err: Error) => {
      finish({
        stdout,
        stderr,
        exitCode: null,
        timedOut,
        spawnError: err.message,
      });
    });

    child.on("close", (code: number | null) => {
      finish({
        stdout,
        stderr,
        exitCode: code,
        timedOut,
        spawnError: null,
      });
    });
  });

function finiteOrNull(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

const WINDOWS_SHIM_JS_CANDIDATES = [
  join("node_modules", "@wilson1030", "riglock", "bin", "riglock.js"),
  join("..", "@wilson1030", "riglock", "bin", "riglock.js"),
];

export interface ResolvedCliInvocation {
  readonly command: string | null;
  readonly prefixArgs: readonly string[];
  readonly error: string | null;
}

function isFile(filePath: string): boolean {
  try {
    return statSync(filePath).isFile();
  } catch {
    return false;
  }
}

function isExecutableFile(filePath: string): boolean {
  if (!isFile(filePath)) {
    return false;
  }
  if (process.platform === "win32") {
    return true;
  }
  try {
    accessSync(filePath, constants.X_OK);
    return true;
  } catch {
    return false;
  }
}

function resolveJsFromCmdShim(shimPath: string): string | null {
  const shimDir = dirname(shimPath);
  for (const rel of WINDOWS_SHIM_JS_CANDIDATES) {
    const candidate = resolve(shimDir, rel);
    if (isFile(candidate)) {
      return candidate;
    }
  }
  try {
    const content = readFileSync(shimPath, "utf8");
    const match = /"(?:%dp0%|%~dp0)[\\/]([^"]+?riglock\.js)"/i.exec(content);
    if (match && match[1]) {
      const candidate = resolve(shimDir, match[1]);
      if (isFile(candidate)) {
        return candidate;
      }
    }
  } catch {
    return null;
  }
  return null;
}

function getPathValue(env: NodeJS.ProcessEnv): string {
  for (const [key, val] of Object.entries(env)) {
    if (key.toUpperCase() === "PATH" && typeof val === "string") {
      return val;
    }
  }
  return "";
}

export function resolveCliInvocation(
  command: string,
  prefixArgs: readonly string[],
  env: NodeJS.ProcessEnv,
  platform: NodeJS.Platform = process.platform,
): ResolvedCliInvocation {
  const trimmed = command.trim();
  if (!trimmed) {
    return { command: null, prefixArgs: [], error: "CLI command is empty." };
  }

  if (platform === "win32") {
    const ext = extname(trimmed).toLowerCase();
    if (ext === ".cmd" || ext === ".bat") {
      const shimPath = isAbsolute(trimmed) ? trimmed : resolve(trimmed);
      const jsEntry = existsSync(shimPath) ? resolveJsFromCmdShim(shimPath) : null;
      if (jsEntry) {
        return {
          command: process.execPath,
          prefixArgs: [jsEntry, ...prefixArgs],
          error: null,
        };
      }
      return {
        command: null,
        prefixArgs: [],
        error: `Cannot launch Windows shim '${trimmed}' without a shell and no backing riglock.js entrypoint was found.`,
      };
    }
    if (trimmed === "riglock" && prefixArgs.length === 0) {
      const pathDirs = getPathValue(env)
        .split(delimiter)
        .map((entry) => entry.trim().replace(/^"(.*)"$/, "$1"))
        .filter((entry) => entry.length > 0);
      for (const dir of pathDirs) {
        const exeCandidate = join(dir, "riglock.exe");
        if (isFile(exeCandidate)) {
          return { command: exeCandidate, prefixArgs: [], error: null };
        }
        const cmdCandidate = join(dir, "riglock.cmd");
        if (isFile(cmdCandidate)) {
          const jsEntry = resolveJsFromCmdShim(cmdCandidate);
          if (jsEntry) {
            return { command: process.execPath, prefixArgs: [jsEntry], error: null };
          }
        }
      }
    }
    return { command: trimmed, prefixArgs, error: null };
  }

  if (trimmed === "riglock" && prefixArgs.length === 0) {
    const pathDirs = getPathValue(env).split(delimiter).filter((entry) => entry.length > 0);
    for (const dir of pathDirs) {
      const candidate = join(dir, "riglock");
      if (isExecutableFile(candidate)) {
        return { command: candidate, prefixArgs: [], error: null };
      }
    }
  }
  return { command: trimmed, prefixArgs, error: null };
}

function parseJsonObject(
  result: CommandExecResult,
  label: string,
): { data: Record<string, unknown> | null; error: string | null } {
  if (result.timedOut) {
    return { data: null, error: `${label} timed out.` };
  }
  if (result.spawnError) {
    return { data: null, error: `${label} failed to spawn: ${sanitizeText(result.spawnError)}` };
  }
  if (result.exitCode !== 0) {
    const stderrNote = result.stderr.trim() ? `: ${sanitizeText(result.stderr)}` : "";
    const codeLabel = result.exitCode === null ? "signal/unknown" : String(result.exitCode);
    return { data: null, error: `${label} exited with code ${codeLabel}${stderrNote}` };
  }
  const trimmed = result.stdout.trim();
  if (trimmed.length === 0) {
    const stderrNote = result.stderr.trim() ? `: ${sanitizeText(result.stderr)}` : "";
    return { data: null, error: `${label} produced empty output${stderrNote}` };
  }
  let parsed: unknown;
  try {
    parsed = JSON.parse(trimmed);
  } catch (err) {
    const msg = err instanceof Error ? err.message : String(err);
    return { data: null, error: `${label} returned malformed JSON: ${msg}` };
  }
  if (!isRecord(parsed)) {
    return { data: null, error: `${label} returned non-object JSON.` };
  }
  return { data: parsed, error: null };
}

export class RigLockCliClient {
  private readonly command: string;
  private readonly prefixArgs: readonly string[];
  private readonly timeoutMs: number;
  private readonly maxOutputBytes: number;
  private readonly env: NodeJS.ProcessEnv;
  private readonly exec: CommandExecutor;
  private readonly usesCustomExec: boolean;

  constructor(options: CliClientOptions = {}) {
    this.command = options.cliCommand ?? "riglock";
    this.prefixArgs = options.cliPrefixArgs ?? [];
    this.timeoutMs = options.timeoutMs ?? DEFAULT_TIMEOUT_MS;
    this.maxOutputBytes = options.maxOutputBytes ?? DEFAULT_MAX_OUTPUT_BYTES;
    this.env = options.env ?? buildScrubbedEnv();
    this.exec = options.exec ?? defaultCommandExecutor;
    this.usesCustomExec = options.exec !== undefined;
  }

  private run(
    repoPath: string,
    subArgs: readonly string[],
    signal?: AbortSignal,
  ): Promise<CommandExecResult> {
    let command = this.command;
    let prefixArgs = this.prefixArgs;
    if (!this.usesCustomExec) {
      const resolved = resolveCliInvocation(this.command, this.prefixArgs, this.env);
      if (!resolved.command) {
        return Promise.resolve({
          stdout: "",
          stderr: "",
          exitCode: null,
          timedOut: false,
          spawnError: resolved.error ?? `Unable to resolve CLI command '${this.command}'.`,
        });
      }
      command = resolved.command;
      prefixArgs = resolved.prefixArgs;
    }
    return this.exec(command, [...prefixArgs, ...subArgs], {
      cwd: repoPath,
      timeoutMs: this.timeoutMs,
      maxOutputBytes: this.maxOutputBytes,
      env: this.env,
      signal,
    });
  }

  async check(repoPath: string, signal?: AbortSignal): Promise<ParsedEnvelopeResult> {
    const res = await this.run(
      repoPath,
      ["check", "--repo", repoPath, "--spine", "python", "--read-only", "--format", "json"],
      signal,
    );
    if (res.timedOut) {
      return unmeasuredEnvelopeResult(`riglock check timed out after ${this.timeoutMs}ms.`);
    }
    if (res.spawnError) {
      return unmeasuredEnvelopeResult(`riglock check failed to spawn: ${res.spawnError}`);
    }
    if (res.exitCode === null) {
      return unmeasuredEnvelopeResult("riglock check terminated abnormally without an exit code.");
    }
    const parsed = parseEnvelopeJson(res.stdout);
    if (!parsed.envelope) {
      return parsed;
    }
    const expectedExit = exitCodeForStatus(parsed.envelope.status);
    if (res.exitCode !== expectedExit) {
      return unmeasuredEnvelopeResult(
        `riglock check exited ${res.exitCode}, inconsistent with envelope status '${parsed.envelope.status}' (expected ${expectedExit}).`,
      );
    }
    return parsed;
  }

  async stats(repoPath: string, signal?: AbortSignal): Promise<RigLockStatsSnapshot> {
    const res = await this.run(repoPath, ["stats", "--repo", repoPath, "--json"], signal);
    const { data, error } = parseJsonObject(res, "riglock stats");
    if (!data) {
      return {
        ok: false,
        window: null,
        generatedAt: null,
        ledgerVerified: null,
        firstPassRate: null,
        recurrenceRate: null,
        gateCatchRate: null,
        medianCheckMs: null,
        error,
      };
    }
    return {
      ok: true,
      window: typeof data.window === "string" ? data.window : null,
      generatedAt: typeof data.generated_at === "string" ? data.generated_at : null,
      ledgerVerified: typeof data.ledger_verified === "boolean" ? data.ledger_verified : null,
      firstPassRate: finiteOrNull(data.first_pass_rate),
      recurrenceRate: finiteOrNull(data.recurrence_rate),
      gateCatchRate: finiteOrNull(data.gate_catch_rate),
      medianCheckMs: finiteOrNull(data.median_check_ms),
      error: null,
    };
  }

  async hotspots(
    repoPath: string,
    limit = 5,
    signal?: AbortSignal,
  ): Promise<HotspotsSnapshot> {
    const capped = Math.max(1, Math.min(5, Math.floor(limit)));
    const res = await this.run(
      repoPath,
      ["hotspots", "--repo", repoPath, "--limit", String(capped), "--json"],
      signal,
    );
    const { data, error } = parseJsonObject(res, "riglock hotspots");
    if (!data) {
      return { ok: false, commitsAnalyzed: 0, hotspots: [], error };
    }
    if (data.schema !== undefined && data.schema !== HOTSPOTS_SCHEMA) {
      return {
        ok: false,
        commitsAnalyzed: 0,
        hotspots: [],
        error: `Unexpected hotspots schema '${sanitizeText(data.schema)}'.`,
      };
    }
    const rawList = Array.isArray(data.hotspots) ? data.hotspots : [];
    const items: HotspotItem[] = [];
    for (const entry of rawList) {
      if (!isRecord(entry) || typeof entry.path !== "string") {
        continue;
      }
      items.push({
        path: sanitizeText(entry.path, 200),
        commits: finiteOrNull(entry.commits) ?? 0,
        addedLines: finiteOrNull(entry.added_lines) ?? 0,
        deletedLines: finiteOrNull(entry.deleted_lines) ?? 0,
        churnLines: finiteOrNull(entry.churn_lines) ?? 0,
        fixCommits: finiteOrNull(entry.fix_commits) ?? 0,
        riskScore: finiteOrNull(entry.risk_score) ?? 0,
      });
      if (items.length >= capped) {
        break;
      }
    }
    return {
      ok: true,
      commitsAnalyzed: finiteOrNull(data.commits_analyzed) ?? 0,
      hotspots: items,
      error: null,
    };
  }

  async packs(repoPath: string, signal?: AbortSignal): Promise<PacksSnapshot> {
    const res = await this.run(repoPath, ["pack", "list", "--repo", repoPath, "--json"], signal);
    const { data, error } = parseJsonObject(res, "riglock pack list");
    if (!data) {
      return { ok: false, packs: [], error };
    }
    const rawPacks = Array.isArray(data.packs) ? data.packs : [];
    const packs: FailurePackItem[] = [];
    for (const entry of rawPacks) {
      if (!isRecord(entry) || typeof entry.pack_id !== "string") {
        continue;
      }
      const rawMode = entry.mode;
      const mode: FailurePackItem["mode"] =
        rawMode === "shadow" || rawMode === "enforce" ? rawMode : "unknown";
      packs.push({
        packId: sanitizeText(entry.pack_id, 64),
        title: sanitizeText(entry.title ?? entry.pack_id, 120),
        description: sanitizeText(entry.description ?? "", 240),
        mode,
        defaultMode: typeof entry.default_mode === "string" ? entry.default_mode : "shadow",
        ruleCount: Array.isArray(entry.rules) ? entry.rules.length : 0,
      });
    }
    return { ok: true, packs, error: null };
  }

  async claims(repoPath: string, signal?: AbortSignal): Promise<ClaimsSnapshot> {
    const res = await this.run(repoPath, ["claim", "list", "--repo", repoPath, "--json"], signal);
    const { data, error } = parseJsonObject(res, "riglock claim list");
    if (!data) {
      return { ok: false, claims: [], error };
    }
    const rawClaims = Array.isArray(data.claims) ? data.claims : [];
    const claims: ScopeClaimItem[] = [];
    for (const entry of rawClaims) {
      if (!isRecord(entry) || typeof entry.claim_id !== "string") {
        continue;
      }
      const paths = Array.isArray(entry.paths)
        ? entry.paths.filter((p): p is string => typeof p === "string")
        : [];
      claims.push({
        claimId: sanitizeText(entry.claim_id, 64),
        owner: sanitizeText(entry.owner ?? "", 64),
        issueOrPr: sanitizeText(entry.issue_or_pr ?? "", 64),
        paths,
        acquiredAt: finiteOrNull(entry.acquired_at) ?? 0,
        expiresAt: finiteOrNull(entry.expires_at) ?? 0,
        status: typeof entry.status === "string" ? entry.status : "unknown",
      });
    }
    return { ok: true, claims, error: null };
  }

  async landQueue(repoPath: string, signal?: AbortSignal): Promise<LandQueueSnapshot> {
    const res = await this.run(repoPath, ["land", "list", "--repo", repoPath, "--json"], signal);
    const { data, error } = parseJsonObject(res, "riglock land list");
    if (!data) {
      return { ok: false, entries: [], error };
    }
    const rawEntries = Array.isArray(data.entries) ? data.entries : [];
    const entries: LandQueueEntry[] = [];
    for (const entry of rawEntries) {
      if (!isRecord(entry) || typeof entry.entry_id !== "string") {
        continue;
      }
      entries.push({
        seq: finiteOrNull(entry.seq) ?? 0,
        entryId: sanitizeText(entry.entry_id, 64),
        candidateRef: sanitizeText(entry.candidate_ref ?? "", 120),
        targetBranch: sanitizeText(entry.target_branch ?? "", 80),
        owner: sanitizeText(entry.owner ?? "", 64),
        issueOrPr: sanitizeText(entry.issue_or_pr ?? "", 64),
        status: typeof entry.status === "string" ? entry.status : "unknown",
        updatedAt: finiteOrNull(entry.updated_at) ?? 0,
      });
    }
    return { ok: true, entries, error: null };
  }
}
