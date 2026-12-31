import {
  ENVELOPE_SCHEMA,
  type CoverageStatus,
  type ParsedEnvelopeResult,
  type RigLockDisplayStatus,
  type RigLockEnvelopeStatus,
  type RigLockEnvelopeV1,
  type RigLockViolation,
} from "./types.js";

const VALID_ENVELOPE_STATUSES = new Set<RigLockEnvelopeStatus>([
  "pass",
  "fail",
  "blocked",
  "audit_required",
  "error",
]);

const VALID_COVERAGE_STATUSES = new Set<CoverageStatus>([
  "pass",
  "fail",
  "skipped",
  "missing",
]);

const SHA40_RE = /^[0-9a-f]{40}$/;

const ANSI_ESCAPE_RE =
  /\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-?]*[ -/]*[@-~]|\x1b[@-Z\\-_]/g;

export function sanitizeText(value: unknown, maxLength = 240): string {
  const cleaned = String(value ?? "").replace(ANSI_ESCAPE_RE, "").trim();
  if (cleaned.length <= maxLength) {
    return cleaned;
  }
  return `${cleaned.slice(0, Math.max(0, maxLength - 3))}...`;
}

export function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

export function statusToDisplay(status: RigLockEnvelopeStatus): RigLockDisplayStatus {
  switch (status) {
    case "pass":
      return "PASS";
    case "fail":
      return "FAIL";
    case "blocked":
      return "BLOCKED";
    case "audit_required":
      return "AUDIT_REQUIRED";
    case "error":
      return "UNMEASURED";
  }
}

export function exitCodeForStatus(status: RigLockEnvelopeStatus): number {
  switch (status) {
    case "pass":
      return 0;
    case "fail":
    case "blocked":
      return 2;
    case "audit_required":
      return 3;
    case "error":
      return 1;
  }
}

export function unmeasuredEnvelopeResult(error: string): ParsedEnvelopeResult {
  return {
    ok: false,
    displayStatus: "UNMEASURED",
    envelope: null,
    exitCode: 1,
    failClosed: true,
    error: sanitizeText(error, 300),
  };
}

export function validateEnvelopeV1(payload: unknown): {
  envelope: RigLockEnvelopeV1 | null;
  errors: string[];
} {
  const errors: string[] = [];
  if (!isRecord(payload)) {
    return { envelope: null, errors: ["Envelope must be a JSON object."] };
  }
  if (payload.schema_version !== ENVELOPE_SCHEMA) {
    errors.push(
      `Expected schema_version '${ENVELOPE_SCHEMA}', got '${String(payload.schema_version)}'.`,
    );
  }
  const status = payload.status;
  if (typeof status !== "string" || !VALID_ENVELOPE_STATUSES.has(status as RigLockEnvelopeStatus)) {
    errors.push(`Invalid status '${String(status)}'.`);
  }
  const head = payload.head;
  if (head !== null && (typeof head !== "string" || !SHA40_RE.test(head))) {
    errors.push("Invalid head; expected 40-char lowercase hex sha or null.");
  }
  const timestamp = payload.timestamp;
  if (typeof timestamp !== "string" || timestamp.trim().length === 0) {
    errors.push("Field 'timestamp' must be a non-empty ISO-8601 string.");
  }
  const rawCoverage = payload.coverage;
  const coverage: Record<string, CoverageStatus> = {};
  if (!isRecord(rawCoverage)) {
    errors.push("Field 'coverage' must be a JSON object.");
  } else {
    for (const [key, value] of Object.entries(rawCoverage)) {
      if (typeof value !== "string" || !VALID_COVERAGE_STATUSES.has(value as CoverageStatus)) {
        errors.push(`Invalid coverage status '${String(value)}' for check '${key}'.`);
      } else {
        coverage[key] = value as CoverageStatus;
      }
    }
  }
  if (!isRecord(payload.data)) {
    errors.push("Field 'data' must be a JSON object.");
  }
  if (!Array.isArray(payload.violations)) {
    errors.push("Field 'violations' must be a JSON array.");
  } else {
    for (const item of payload.violations) {
      if (!isRecord(item)) {
        errors.push("Each violation entry must be a JSON object.");
        break;
      }
    }
  }

  if (errors.length > 0) {
    return { envelope: null, errors };
  }

  return {
    envelope: {
      schema_version: ENVELOPE_SCHEMA,
      status: payload.status as RigLockEnvelopeStatus,
      head: payload.head as string | null,
      timestamp: payload.timestamp as string,
      coverage,
      data: payload.data as Record<string, unknown>,
      violations: payload.violations as RigLockViolation[],
    },
    errors: [],
  };
}

export function parseEnvelopeJson(raw: string): ParsedEnvelopeResult {
  const trimmed = raw.trim();
  if (trimmed.length === 0) {
    return unmeasuredEnvelopeResult("Empty output from riglock check.");
  }
  let parsed: unknown;
  try {
    parsed = JSON.parse(trimmed);
  } catch (err) {
    const message = err instanceof Error ? err.message : String(err);
    return unmeasuredEnvelopeResult(`Malformed riglock-envelope-v1 JSON: ${message}`);
  }
  const { envelope, errors } = validateEnvelopeV1(parsed);
  if (!envelope) {
    return unmeasuredEnvelopeResult(errors.join(" "));
  }
  const displayStatus = statusToDisplay(envelope.status);
  const errorMessage =
    envelope.status === "error"
      ? sanitizeText(envelope.data.error ?? envelope.data.message ?? "RigLock reported status=error.")
      : null;
  return {
    ok: true,
    displayStatus,
    envelope,
    exitCode: exitCodeForStatus(envelope.status),
    failClosed: envelope.status === "error",
    error: errorMessage,
  };
}

export function shortSha(head: string | null): string | null {
  if (!head) {
    return null;
  }
  return head.slice(0, 7);
}
