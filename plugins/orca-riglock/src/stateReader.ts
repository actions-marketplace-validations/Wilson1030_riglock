import { createHash } from "node:crypto";
import { existsSync, realpathSync } from "node:fs";
import { open, stat } from "node:fs/promises";
import { homedir } from "node:os";
import { basename, dirname, join, resolve, toNamespacedPath } from "node:path";
import type {
  EventLogEntry,
  EventsTailSnapshot,
  FailureLogEntry,
  TailReadResult,
} from "./types.js";

const DEFAULT_MAX_TAIL_BYTES = 256 * 1024;
const DEFAULT_MAX_LINES = 200;

const SAFE_ENV_KEYS = new Set([
  "PATH",
  "HOME",
  "USERPROFILE",
  "HOMEDRIVE",
  "HOMEPATH",
  "SYSTEMROOT",
  "SYSTEMDRIVE",
  "WINDIR",
  "COMSPEC",
  "PATHEXT",
  "TEMP",
  "TMP",
  "TMPDIR",
  "LANG",
  "PYTHONPATH",
  "PYTHONUTF8",
  "PYTHONIOENCODING",
  "PYTHONDONTWRITEBYTECODE",
  "VIRTUAL_ENV",
  "APPDATA",
  "LOCALAPPDATA",
  "PROGRAMDATA",
  "PROGRAMFILES",
  "PROGRAMFILES(X86)",
  "COMMONPROGRAMFILES",
  "NUMBER_OF_PROCESSORS",
  "PROCESSOR_ARCHITECTURE",
  "TERM",
  "COLORTERM",
  "USER",
  "USERNAME",
  "LOGNAME",
  "SHELL",
  "PWD",
  "SHLVL",
  "GIT_AUTHOR_NAME",
  "GIT_AUTHOR_EMAIL",
  "GIT_COMMITTER_NAME",
  "GIT_COMMITTER_EMAIL",
  "GIT_TERMINAL_PROMPT",
  "RIGLOCK_HOME",
  "RIGLOCK_WORKTREE_ROOT",
  "RIGLOCK_TASK_STATE_ROOT",
  "PED_TASK_STATE_ROOT",
  "RIGLOCK_HMAC_KEY_FILE",
  "PED_HMAC_KEY_FILE",
  "RIGLOCK_NO_UPDATE_CHECK",
  "RIGLOCK_NO_UPDATE",
  "RIGLOCK_NO_AUTO_UPDATE",
  "RIGLOCK_DISABLE_AUTO_UPDATE",
  "RIGLOCK_TELEMETRY",
  "XDG_CACHE_HOME",
  "XDG_CONFIG_HOME",
  "NO_COLOR",
  "CI",
]);

const SAFE_ENV_PREFIXES = ["LC_"];
const SECRET_ENV_SUFFIXES = [
  "_KEY",
  "_TOKEN",
  "_SECRET",
  "_PASSWORD",
  "_PASSWD",
  "_CREDENTIAL",
  "_CREDENTIALS",
];
const SECRET_ENV_PREFIXES = [
  "AWS_",
  "OPENAI_",
  "ANTHROPIC_",
  "GEMINI_",
  "DEEPSEEK_",
  "XAI_",
  "GROK_",
  "AZURE_OPENAI_",
  "GOOGLE_API_",
  "RIGLOCK_HMAC_",
  "HF_TOKEN",
  "GITHUB_TOKEN",
  "GH_TOKEN",
  "NPM_TOKEN",
  "GIT_ASKPASS",
  "GIT_CONFIG_",
  "GIT_HTTP_EXTRAHEADER",
  "GIT_SSH_",
  "GIT_EXEC_PATH",
  "GIT_EXTERNAL_DIFF",
];
const HMAC_KEY_FILE_KEYS = new Set(["RIGLOCK_HMAC_KEY_FILE", "PED_HMAC_KEY_FILE"]);

function isSecretEnvName(name: string): boolean {
  const upper = name.toUpperCase();
  if (HMAC_KEY_FILE_KEYS.has(upper)) {
    return false;
  }
  if (SECRET_ENV_PREFIXES.some((prefix) => upper.startsWith(prefix))) {
    return true;
  }
  if (SECRET_ENV_SUFFIXES.some((suffix) => upper.endsWith(suffix))) {
    return true;
  }
  return false;
}

export function buildScrubbedEnv(source: NodeJS.ProcessEnv = process.env): NodeJS.ProcessEnv {
  const env: NodeJS.ProcessEnv = {};
  for (const [key, value] of Object.entries(source)) {
    if (value === undefined) {
      continue;
    }
    const upper = key.toUpperCase();
    if (isSecretEnvName(upper)) {
      continue;
    }
    if (SAFE_ENV_KEYS.has(upper) || SAFE_ENV_PREFIXES.some((prefix) => upper.startsWith(prefix))) {
      env[key] = value;
    }
  }
  env.PYTHONUTF8 = "1";
  env.PYTHONIOENCODING = "utf-8";
  env.PYTHONDONTWRITEBYTECODE = "1";
  return env;
}

function resolveCanonicalPath(target: string): string {
  const initial = resolve(target);
  const missing: string[] = [];
  let current = initial;
  while (true) {
    try {
      // CHANGED Normalize each Win32 lookup, keeping unresolved suffixes verbatim.
      const real = process.platform === "win32"
        ? realpathSync.native(current.replace(/[ .]+$/, ""))
        : realpathSync(current);
      if (!missing.length) return real;
      const result = join(real, ...missing.reverse());
      // ntpath retains the prefix when a missing directory becomes only a missing leaf.
      if (process.platform === "win32" && current.endsWith(" ") && existsSync(dirname(result)) && !existsSync(result)) {
        return toNamespacedPath(result);
      }
      return result;
    } catch {
      const parent = dirname(current);
      if (parent === current) {
        return initial;
      }
      missing.push(basename(current));
      current = parent;
    }
  }
}

// CHANGED Path strips leading dot components before expanding only the first part.
function windowsStateRoot(env: NodeJS.ProcessEnv): string {
  const vars: NodeJS.ProcessEnv = {};
  // Windows child_process passes the first sorted spelling of each variable.
  for (const key of Object.keys(env).sort()) {
    const upper = key.toUpperCase();
    if (SAFE_ENV_KEYS.has(upper)) vars[upper] ??= env[key];
  }
  const root = vars.RIGLOCK_TASK_STATE_ROOT || vars.PED_TASK_STATE_ROOT || "~/.riglock_tasks";
  const path = root.replace(/^(?:\.[\\/]+)+/, "");
  if (!path.startsWith("~")) return path;

  let home = vars.USERPROFILE;
  if (home === undefined && vars.HOMEPATH !== undefined) {
    const part = vars.HOMEPATH;
    home = /^(?:[a-z]:|[\\/]{2})/i.test(part) ? part : (vars.HOMEDRIVE ?? "") + part;
  }
  const user = path.slice(1).split(/[\\/]/, 1)[0] ?? "";
  const other = user !== "" && user !== vars.USERNAME;
  // ntpath.basename preserves an empty last component after a separator.
  if (home === undefined || (other && home.split(/[\\/]/).pop() !== vars.USERNAME)) {
    throw new Error("Could not determine home directory.");
  }
  if (other) home = join(dirname(home), user);
  if (home.startsWith("~")) throw new Error("Could not determine home directory.");
  const rest = path.slice(1 + user.length).replace(/^[\\/]+/, "");
  return home ? join(home, rest) : rest;
}

export function resolveStateRoot(env: NodeJS.ProcessEnv = process.env, cwd = process.cwd()): string {
  if (process.platform === "win32") {
    return resolveCanonicalPath(resolve(cwd, windowsStateRoot(env)));
  }
  const root = env.RIGLOCK_TASK_STATE_ROOT || env.PED_TASK_STATE_ROOT || "~/.riglock_tasks";
  const expanded = root === "~" || root.startsWith("~/") ? join(env.HOME || homedir(), root.slice(1)) : root;
  return resolveCanonicalPath(resolve(cwd, expanded));
}

export function resolveChecksDir(
  repoPath: string,
  env: NodeJS.ProcessEnv = process.env,
): string {
  const resolved = resolveCanonicalPath(repoPath);
  const digest = createHash("sha256").update(resolved, "utf8").digest("hex").slice(0, 10);
  const baseName = basename(resolved).replace(/[^\p{L}\p{N}._-]/gu, "_") || "repo";
  return join(resolveStateRoot(env, resolved), `${baseName}-${digest}`, "checks");
}

function isObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function parseEventLine(parsed: unknown): EventLogEntry | null {
  if (!isObject(parsed)) {
    return null;
  }
  if (
    typeof parsed.passed !== "boolean" ||
    typeof parsed.elapsed_ms !== "number" ||
    !Number.isFinite(parsed.elapsed_ms) ||
    typeof parsed.timestamp !== "number" ||
    !Number.isFinite(parsed.timestamp)
  ) {
    return null;
  }
  return {
    prevLineSha256: typeof parsed.prev_line_sha256 === "string" ? parsed.prev_line_sha256 : "",
    change: typeof parsed.change === "string" ? parsed.change : "",
    passed: parsed.passed,
    elapsedMs: parsed.elapsed_ms,
    timestamp: parsed.timestamp,
    failureCount: Array.isArray(parsed.failures) ? parsed.failures.length : 0,
    override: parsed.override === true,
    preview: parsed.preview === true,
  };
}

function parseFailureLine(parsed: unknown): FailureLogEntry | null {
  if (!isObject(parsed)) {
    return null;
  }
  if (
    typeof parsed.id !== "string" ||
    typeof parsed.violation_code !== "string" ||
    typeof parsed.needs_gate !== "boolean"
  ) {
    return null;
  }
  return {
    id: parsed.id,
    modeId: typeof parsed.mode_id === "string" ? parsed.mode_id : "unknown",
    checkId: typeof parsed.check_id === "string" ? parsed.check_id : "unknown",
    violationCode: parsed.violation_code,
    needsGate: parsed.needs_gate,
    file: typeof parsed.file === "string" ? parsed.file : ".",
    example: typeof parsed.example === "string" ? parsed.example : "",
  };
}

export async function readJsonlTail<T>(
  filePath: string,
  parseLine: (parsed: unknown) => T | null,
  options?: { maxBytes?: number; maxLines?: number },
): Promise<TailReadResult<T>> {
  const maxBytes = options?.maxBytes ?? DEFAULT_MAX_TAIL_BYTES;
  const maxLines = options?.maxLines ?? DEFAULT_MAX_LINES;

  let fileSize = 0;
  try {
    const info = await stat(filePath);
    if (!info.isFile()) {
      return {
        exists: false,
        path: filePath,
        entries: [],
        malformedLines: 0,
        truncated: false,
        error: "Target path is not a regular file.",
      };
    }
    fileSize = info.size;
  } catch (err) {
    const code = (err as NodeJS.ErrnoException).code;
    if (code === "ENOENT") {
      return {
        exists: false,
        path: filePath,
        entries: [],
        malformedLines: 0,
        truncated: false,
        error: null,
      };
    }
    return {
      exists: false,
      path: filePath,
      entries: [],
      malformedLines: 0,
      truncated: false,
      error: err instanceof Error ? err.message : String(err),
    };
  }

  if (fileSize === 0) {
    return {
      exists: true,
      path: filePath,
      entries: [],
      malformedLines: 0,
      truncated: false,
      error: null,
    };
  }

  const start = Math.max(0, fileSize - maxBytes);
  const length = fileSize - start;
  const byteTruncated = start > 0;

  let text = "";
  const handle = await open(filePath, "r");
  try {
    const buffer = Buffer.allocUnsafe(length);
    let offset = 0;
    while (offset < length) {
      const { bytesRead } = await handle.read(buffer, offset, length - offset, start + offset);
      if (bytesRead === 0) {
        break;
      }
      offset += bytesRead;
    }
    text = buffer.subarray(0, offset).toString("utf8");
  } catch (err) {
    return {
      exists: true,
      path: filePath,
      entries: [],
      malformedLines: 0,
      truncated: byteTruncated,
      error: err instanceof Error ? err.message : String(err),
    };
  } finally {
    await handle.close();
  }

  let lines = text.split(/\r?\n/);
  if (byteTruncated && lines.length > 0) {
    lines = lines.slice(1);
  }
  const nonEmpty = lines.filter((line) => line.trim().length > 0);
  const lineTruncated = nonEmpty.length > maxLines;
  const tailLines = lineTruncated ? nonEmpty.slice(-maxLines) : nonEmpty;

  const entries: T[] = [];
  let malformedLines = 0;
  for (const line of tailLines) {
    try {
      const parsed: unknown = JSON.parse(line);
      const entry = parseLine(parsed);
      if (entry === null) {
        malformedLines += 1;
      } else {
        entries.push(entry);
      }
    } catch {
      malformedLines += 1;
    }
  }

  return {
    exists: true,
    path: filePath,
    entries,
    malformedLines,
    truncated: byteTruncated || lineTruncated,
    error: null,
  };
}

export async function readCheckTails(
  repoPath: string,
  options?: {
    checksDir?: string;
    env?: NodeJS.ProcessEnv;
    maxBytes?: number;
    maxLines?: number;
  },
): Promise<EventsTailSnapshot> {
  const dir = options?.checksDir ?? resolveChecksDir(repoPath, options?.env);
  const tailOpts = {
    maxBytes: options?.maxBytes ?? DEFAULT_MAX_TAIL_BYTES,
    maxLines: options?.maxLines ?? DEFAULT_MAX_LINES,
  };
  const [events, failures] = await Promise.all([
    readJsonlTail(join(dir, "events.jsonl"), parseEventLine, tailOpts),
    readJsonlTail(join(dir, "failures.jsonl"), parseFailureLine, tailOpts),
  ]);
  return { events, failures };
}
