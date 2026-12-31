import { isRecord, sanitizeText, shortSha } from "./envelope.js";
import type {
  CardBadge,
  CoverageStatus,
  GateAcceptanceCardModel,
  GateHealthCardModel,
  KpiMetric,
  KpisCardModel,
  PluginStateSnapshot,
  RatchetHotspotsCardModel,
  RightPanelCards,
  RigLockDisplayStatus,
  UiTone,
} from "./types.js";

const MAX_VIOLATIONS_DISPLAYED = 10;
const MAX_HOTSPOTS = 5;
const MAX_RATCHET_ALERTS = 10;

function toneForGateStatus(status: RigLockDisplayStatus): UiTone {
  switch (status) {
    case "PASS":
      return "success";
    case "FAIL":
    case "BLOCKED":
      return "danger";
    case "AUDIT_REQUIRED":
      return "warning";
    case "UNMEASURED":
      return "muted";
  }
}

function buildIntegrityBadge(ledgerVerified: boolean | null): CardBadge {
  if (ledgerVerified === true) {
    return { label: "Ledger Integrity", value: "VERIFIED", tone: "success" };
  }
  if (ledgerVerified === false) {
    return { label: "Ledger Integrity", value: "UNVERIFIED", tone: "danger" };
  }
  return { label: "Ledger Integrity", value: "UNMEASURED", tone: "muted" };
}

function formatPercent(value: number | null): string {
  if (value === null || !Number.isFinite(value)) {
    return "UNMEASURED";
  }
  return `${(value * 100).toFixed(1)}%`;
}

function formatLatencyMs(value: number | null): string {
  if (value === null || !Number.isFinite(value)) {
    return "UNMEASURED";
  }
  return `${Math.round(value)} ms`;
}

function renderGateAcceptanceCard(snapshot: PluginStateSnapshot): GateAcceptanceCardModel {
  const { check, land, claims } = snapshot;
  const env = check.envelope;

  const checks: { id: string; status: CoverageStatus }[] = [];
  let pass = 0;
  let fail = 0;
  let skipped = 0;
  let missing = 0;

  if (env) {
    for (const id of Object.keys(env.coverage).sort()) {
      const status = env.coverage[id] ?? "missing";
      checks.push({ id, status });
      if (status === "pass") pass += 1;
      else if (status === "fail") fail += 1;
      else if (status === "skipped") skipped += 1;
      else missing += 1;
    }
  }

  const data = env ? env.data : {};
  const oracleDirect = data.oracle_direct === true;
  const capsuleObj = isRecord(data.contract_capsule) ? data.contract_capsule : null;
  const capsulePresent = capsuleObj !== null;
  const mutationObj = capsuleObj && isRecord(capsuleObj.mutation) ? capsuleObj.mutation : null;
  const capsuleMutationStatus =
    mutationObj && typeof mutationObj.status === "string"
      ? sanitizeText(mutationObj.status, 32).toUpperCase()
      : null;
  const risk = typeof data.risk === "string" ? sanitizeText(data.risk, 32) : null;
  const hmacVerified =
    typeof data.hmac_verified === "boolean"
      ? data.hmac_verified
      : typeof data.gate_hmac_verified === "boolean"
        ? data.gate_hmac_verified
        : null;

  let acceptanceMode: "oracle_direct" | "independent_audit" | "unmeasured" = "unmeasured";
  if (env) {
    if (env.status === "audit_required") {
      acceptanceMode = "independent_audit";
    } else if (oracleDirect) {
      acceptanceMode = "oracle_direct";
    }
  }

  let queued = 0;
  let inProgress = 0;
  let landed = 0;
  let bounced = 0;
  for (const entry of land.entries) {
    if (entry.status === "queued") queued += 1;
    else if (entry.status === "in_progress") inProgress += 1;
    else if (entry.status === "landed") landed += 1;
    else if (entry.status === "bounced") bounced += 1;
  }
  const latestLand = land.entries.length > 0 ? land.entries[land.entries.length - 1] ?? null : null;
  const landTone: UiTone = !land.ok
    ? "muted"
    : bounced > 0
      ? "danger"
      : inProgress > 0 || queued > 0
        ? "warning"
        : landed > 0
          ? "success"
          : "info";
  const landValue = !land.ok
    ? "UNMEASURED"
    : land.entries.length === 0
      ? "IDLE"
      : `${queued} queued / ${inProgress} active / ${bounced} bounced`;

  const activeClaims = claims.claims.filter((c) => c.status === "active");
  const claimTone: UiTone = !claims.ok
    ? "muted"
    : activeClaims.length > 0
      ? "info"
      : "muted";
  const claimValue = !claims.ok ? "UNMEASURED" : `${activeClaims.length} active`;

  const violations = env
    ? env.violations.slice(0, MAX_VIOLATIONS_DISPLAYED).map((v) => ({
        code: sanitizeText(v.rule_id ?? v.code ?? "VIOLATION", 64),
        file: sanitizeText(v.file ?? v.path ?? ".", 120),
        message: sanitizeText(v.message ?? v.detail ?? "", 200),
      }))
    : [];

  return {
    id: "gate-acceptance",
    title: "Gate & Acceptance State",
    order: 1,
    status: check.displayStatus,
    tone: toneForGateStatus(check.displayStatus),
    headShort: env ? shortSha(env.head) : null,
    timestamp: env ? env.timestamp : null,
    failClosed: check.failClosed,
    error: check.error,
    coverage: {
      total: checks.length,
      pass,
      fail,
      skipped,
      missing,
      checks,
    },
    acceptance: {
      mode: acceptanceMode,
      oracleDirect,
      capsulePresent,
      capsuleMutationStatus,
      risk,
      hmacVerified,
    },
    landBadge: {
      label: "riglock land",
      value: landValue,
      tone: landTone,
      total: land.entries.length,
      queued,
      inProgress,
      landed,
      bounced,
      latestEntryId: latestLand ? latestLand.entryId : null,
      latestStatus: latestLand ? latestLand.status : null,
    },
    claimBadge: {
      label: "Scope Claims",
      value: claimValue,
      tone: claimTone,
      activeCount: activeClaims.length,
      claims: activeClaims.map((c) => ({
        claimId: c.claimId,
        owner: sanitizeText(c.owner, 64),
        issueOrPr: sanitizeText(c.issueOrPr, 64),
        paths: c.paths.map((p) => sanitizeText(p, 120)),
      })),
    },
    violations,
    violationCount: env ? env.violations.length : 0,
  };
}

function renderKpisCard(snapshot: PluginStateSnapshot): KpisCardModel {
  const { stats } = snapshot;
  const ledgerVerified = stats.ok ? stats.ledgerVerified : null;
  const integrityBadge = buildIntegrityBadge(ledgerVerified);

  const metrics: KpiMetric[] = [
    {
      id: "first_pass_rate",
      label: "First-Pass Rate",
      raw: stats.firstPassRate,
      formatted: formatPercent(stats.firstPassRate),
      tone:
        stats.firstPassRate === null
          ? "muted"
          : stats.firstPassRate >= 0.8
            ? "success"
            : stats.firstPassRate >= 0.5
              ? "warning"
              : "danger",
    },
    {
      id: "recurrence_rate",
      label: "Recurrence Rate",
      raw: stats.recurrenceRate,
      formatted: formatPercent(stats.recurrenceRate),
      tone:
        stats.recurrenceRate === null
          ? "muted"
          : stats.recurrenceRate === 0
            ? "success"
            : stats.recurrenceRate <= 0.1
              ? "warning"
              : "danger",
    },
    {
      id: "gate_catch_rate",
      label: "Gate Catch Rate",
      raw: stats.gateCatchRate,
      formatted: formatPercent(stats.gateCatchRate),
      tone: stats.gateCatchRate === null ? "muted" : "info",
    },
    {
      id: "median_check_ms",
      label: "Median Check Latency",
      raw: stats.medianCheckMs,
      formatted: formatLatencyMs(stats.medianCheckMs),
      tone:
        stats.medianCheckMs === null
          ? "muted"
          : stats.medianCheckMs <= 200
            ? "success"
            : stats.medianCheckMs <= 1000
              ? "warning"
              : "danger",
    },
  ];

  return {
    id: "kpis",
    title: "4 Verifiable KPIs",
    order: 2,
    window: stats.window,
    generatedAt: stats.generatedAt,
    ledgerVerified,
    integrityBadge,
    metrics,
    error: stats.error,
  };
}

function renderRatchetHotspotsCard(snapshot: PluginStateSnapshot): RatchetHotspotsCardModel {
  const { failures } = snapshot.tails;
  const { hotspots } = snapshot;

  const needsGate = failures.entries.filter((entry) => entry.needsGate);
  const alerts = needsGate
    .slice(-MAX_RATCHET_ALERTS)
    .reverse()
    .map((entry) => ({
      id: sanitizeText(entry.id, 64),
      modeId: sanitizeText(entry.modeId, 64),
      checkId: sanitizeText(entry.checkId, 64),
      violationCode: sanitizeText(entry.violationCode, 64),
      file: sanitizeText(entry.file, 160),
      example: sanitizeText(entry.example, 160),
    }));

  const top5 = hotspots.hotspots.slice(0, MAX_HOTSPOTS);

  return {
    id: "ratchet-hotspots",
    title: "Failure Ratchet & Hotspots Top 5",
    order: 3,
    needsGateCount: needsGate.length,
    alertTone: failures.error ? "muted" : needsGate.length > 0 ? "danger" : "success",
    alerts,
    totalFailureRowsRead: failures.entries.length,
    failureReadError: failures.error,
    commitsAnalyzed: hotspots.commitsAnalyzed,
    hotspots: top5,
    hotspotsError: hotspots.error,
  };
}

function renderGateHealthCard(snapshot: PluginStateSnapshot): GateHealthCardModel {
  const { stats, packs, tails } = snapshot;
  const ledgerVerified = stats.ok ? stats.ledgerVerified : null;
  const integrityBadge = buildIntegrityBadge(ledgerVerified);

  let enforceCount = 0;
  let shadowCount = 0;
  for (const pack of packs.packs) {
    if (pack.mode === "enforce") enforceCount += 1;
    else if (pack.mode === "shadow") shadowCount += 1;
  }

  let passed = 0;
  let failed = 0;
  let overrides = 0;
  for (const ev of tails.events.entries) {
    if (ev.passed) passed += 1;
    else failed += 1;
    if (ev.override) overrides += 1;
  }
  const lastEvent =
    tails.events.entries.length > 0
      ? tails.events.entries[tails.events.entries.length - 1] ?? null
      : null;

  return {
    id: "gate-health",
    title: "Gate Health & Shadow Incubator",
    order: 4,
    integrityBadge,
    ledgerVerified,
    enforceCount,
    shadowCount,
    packs: packs.packs,
    packsError: packs.error,
    eventHealth: {
      available: tails.events.exists && tails.events.error === null,
      count: tails.events.entries.length,
      passed,
      failed,
      overrides,
      lastElapsedMs: lastEvent ? lastEvent.elapsedMs : null,
      malformedLines: tails.events.malformedLines,
      truncated: tails.events.truncated,
      error: tails.events.error,
    },
  };
}

export function renderRightPanelCards(snapshot: PluginStateSnapshot): RightPanelCards {
  return [
    renderGateAcceptanceCard(snapshot),
    renderKpisCard(snapshot),
    renderRatchetHotspotsCard(snapshot),
    renderGateHealthCard(snapshot),
  ];
}
