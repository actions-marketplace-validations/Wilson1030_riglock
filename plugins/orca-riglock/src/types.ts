export const ENVELOPE_SCHEMA = "riglock-envelope-v1" as const;
export const HOTSPOTS_SCHEMA = "riglock-hotspots-v1" as const;
export const PLUGIN_ID = "orca-riglock" as const;

export const STATUS_CHIP_ID = "orca-riglock.statusChip" as const;
export const CMD_REFRESH = "orca-riglock.refresh" as const;
export const CMD_OPEN_PANEL = "orca-riglock.openPanel" as const;
export const CMD_REFRESH_AND_OPEN = "orca-riglock.refreshAndOpenPanel" as const;

export type RigLockEnvelopeStatus =
  | "pass"
  | "fail"
  | "blocked"
  | "audit_required"
  | "error";

export type RigLockDisplayStatus =
  | "PASS"
  | "FAIL"
  | "BLOCKED"
  | "AUDIT_REQUIRED"
  | "UNMEASURED";

export type CoverageStatus = "pass" | "fail" | "skipped" | "missing";

export interface RigLockViolation {
  readonly rule_id?: string;
  readonly code?: string;
  readonly file?: string;
  readonly path?: string;
  readonly line?: number;
  readonly message?: string;
  readonly severity?: string;
  readonly [key: string]: unknown;
}

export interface RigLockEnvelopeV1 {
  readonly schema_version: typeof ENVELOPE_SCHEMA;
  readonly status: RigLockEnvelopeStatus;
  readonly head: string | null;
  readonly timestamp: string;
  readonly coverage: Readonly<Record<string, CoverageStatus>>;
  readonly data: Readonly<Record<string, unknown>>;
  readonly violations: readonly RigLockViolation[];
}

export interface ParsedEnvelopeResult {
  readonly ok: boolean;
  readonly displayStatus: RigLockDisplayStatus;
  readonly envelope: RigLockEnvelopeV1 | null;
  readonly exitCode: number;
  readonly failClosed: boolean;
  readonly error: string | null;
}

export interface RigLockStatsSnapshot {
  readonly ok: boolean;
  readonly window: string | null;
  readonly generatedAt: string | null;
  readonly ledgerVerified: boolean | null;
  readonly firstPassRate: number | null;
  readonly recurrenceRate: number | null;
  readonly gateCatchRate: number | null;
  readonly medianCheckMs: number | null;
  readonly error: string | null;
}

export interface HotspotItem {
  readonly path: string;
  readonly commits: number;
  readonly addedLines: number;
  readonly deletedLines: number;
  readonly churnLines: number;
  readonly fixCommits: number;
  readonly riskScore: number;
}

export interface HotspotsSnapshot {
  readonly ok: boolean;
  readonly commitsAnalyzed: number;
  readonly hotspots: readonly HotspotItem[];
  readonly error: string | null;
}

export interface FailurePackItem {
  readonly packId: string;
  readonly title: string;
  readonly description: string;
  readonly mode: "shadow" | "enforce" | "unknown";
  readonly defaultMode: string;
  readonly ruleCount: number;
}

export interface PacksSnapshot {
  readonly ok: boolean;
  readonly packs: readonly FailurePackItem[];
  readonly error: string | null;
}

export interface ScopeClaimItem {
  readonly claimId: string;
  readonly owner: string;
  readonly issueOrPr: string;
  readonly paths: readonly string[];
  readonly acquiredAt: number;
  readonly expiresAt: number;
  readonly status: string;
}

export interface ClaimsSnapshot {
  readonly ok: boolean;
  readonly claims: readonly ScopeClaimItem[];
  readonly error: string | null;
}

export interface LandQueueEntry {
  readonly seq: number;
  readonly entryId: string;
  readonly candidateRef: string;
  readonly targetBranch: string;
  readonly owner: string;
  readonly issueOrPr: string;
  readonly status: string;
  readonly updatedAt: number;
}

export interface LandQueueSnapshot {
  readonly ok: boolean;
  readonly entries: readonly LandQueueEntry[];
  readonly error: string | null;
}

export interface EventLogEntry {
  readonly prevLineSha256: string;
  readonly change: string;
  readonly passed: boolean;
  readonly elapsedMs: number;
  readonly timestamp: number;
  readonly failureCount: number;
  readonly override: boolean;
  readonly preview: boolean;
}

export interface FailureLogEntry {
  readonly id: string;
  readonly modeId: string;
  readonly checkId: string;
  readonly violationCode: string;
  readonly needsGate: boolean;
  readonly file: string;
  readonly example: string;
}

export interface TailReadResult<T> {
  readonly exists: boolean;
  readonly path: string;
  readonly entries: readonly T[];
  readonly malformedLines: number;
  readonly truncated: boolean;
  readonly error: string | null;
}

export interface EventsTailSnapshot {
  readonly events: TailReadResult<EventLogEntry>;
  readonly failures: TailReadResult<FailureLogEntry>;
}

export interface PluginStateSnapshot {
  readonly repoPath: string;
  readonly refreshedAt: string;
  readonly check: ParsedEnvelopeResult;
  readonly stats: RigLockStatsSnapshot;
  readonly hotspots: HotspotsSnapshot;
  readonly packs: PacksSnapshot;
  readonly claims: ClaimsSnapshot;
  readonly land: LandQueueSnapshot;
  readonly tails: EventsTailSnapshot;
}

export type UiTone = "success" | "danger" | "warning" | "info" | "muted";

export interface StatusBarChipAction {
  readonly commandId: string;
  readonly label: string;
}

export interface StatusBarChipModel {
  readonly id: typeof STATUS_CHIP_ID;
  readonly text: string;
  readonly status: RigLockDisplayStatus;
  readonly tone: UiTone;
  readonly icon: string;
  readonly tooltip: string;
  readonly violationCount: number;
  readonly headShort: string | null;
  readonly primaryAction: StatusBarChipAction;
  readonly secondaryActions: readonly StatusBarChipAction[];
}

export interface CardBadge {
  readonly label: string;
  readonly value: string;
  readonly tone: UiTone;
}

export interface GateAcceptanceCardModel {
  readonly id: "gate-acceptance";
  readonly title: "Gate & Acceptance State";
  readonly order: 1;
  readonly status: RigLockDisplayStatus;
  readonly tone: UiTone;
  readonly headShort: string | null;
  readonly timestamp: string | null;
  readonly failClosed: boolean;
  readonly error: string | null;
  readonly coverage: {
    readonly total: number;
    readonly pass: number;
    readonly fail: number;
    readonly skipped: number;
    readonly missing: number;
    readonly checks: readonly { readonly id: string; readonly status: CoverageStatus }[];
  };
  readonly acceptance: {
    readonly mode: "oracle_direct" | "independent_audit" | "unmeasured";
    readonly oracleDirect: boolean;
    readonly capsulePresent: boolean;
    readonly capsuleMutationStatus: string | null;
    readonly risk: string | null;
    readonly hmacVerified: boolean | null;
  };
  readonly landBadge: CardBadge & {
    readonly total: number;
    readonly queued: number;
    readonly inProgress: number;
    readonly landed: number;
    readonly bounced: number;
    readonly latestEntryId: string | null;
    readonly latestStatus: string | null;
  };
  readonly claimBadge: CardBadge & {
    readonly activeCount: number;
    readonly claims: readonly {
      readonly claimId: string;
      readonly owner: string;
      readonly issueOrPr: string;
      readonly paths: readonly string[];
    }[];
  };
  readonly violations: readonly {
    readonly code: string;
    readonly file: string;
    readonly message: string;
  }[];
  readonly violationCount: number;
}

export interface KpiMetric {
  readonly id: "first_pass_rate" | "recurrence_rate" | "gate_catch_rate" | "median_check_ms";
  readonly label: string;
  readonly raw: number | null;
  readonly formatted: string;
  readonly tone: UiTone;
}

export interface KpisCardModel {
  readonly id: "kpis";
  readonly title: "4 Verifiable KPIs";
  readonly order: 2;
  readonly window: string | null;
  readonly generatedAt: string | null;
  readonly ledgerVerified: boolean | null;
  readonly integrityBadge: CardBadge;
  readonly metrics: readonly KpiMetric[];
  readonly error: string | null;
}

export interface RatchetHotspotsCardModel {
  readonly id: "ratchet-hotspots";
  readonly title: "Failure Ratchet & Hotspots Top 5";
  readonly order: 3;
  readonly needsGateCount: number;
  readonly alertTone: UiTone;
  readonly alerts: readonly {
    readonly id: string;
    readonly modeId: string;
    readonly checkId: string;
    readonly violationCode: string;
    readonly file: string;
    readonly example: string;
  }[];
  readonly totalFailureRowsRead: number;
  readonly failureReadError: string | null;
  readonly commitsAnalyzed: number;
  readonly hotspots: readonly HotspotItem[];
  readonly hotspotsError: string | null;
}

export interface GateHealthCardModel {
  readonly id: "gate-health";
  readonly title: "Gate Health & Shadow Incubator";
  readonly order: 4;
  readonly integrityBadge: CardBadge;
  readonly ledgerVerified: boolean | null;
  readonly enforceCount: number;
  readonly shadowCount: number;
  readonly packs: readonly FailurePackItem[];
  readonly packsError: string | null;
  readonly eventHealth: {
    readonly available: boolean;
    readonly count: number;
    readonly passed: number;
    readonly failed: number;
    readonly overrides: number;
    readonly lastElapsedMs: number | null;
    readonly malformedLines: number;
    readonly truncated: boolean;
    readonly error: string | null;
  };
}

export type RightPanelCards = readonly [
  GateAcceptanceCardModel,
  KpisCardModel,
  RatchetHotspotsCardModel,
  GateHealthCardModel,
];

export interface CommandExecResult {
  readonly stdout: string;
  readonly stderr: string;
  readonly exitCode: number | null;
  readonly timedOut: boolean;
  readonly spawnError: string | null;
}

export interface CommandExecOptions {
  readonly cwd: string;
  readonly timeoutMs: number;
  readonly maxOutputBytes: number;
  readonly env?: NodeJS.ProcessEnv;
  readonly signal?: AbortSignal;
}

export type CommandExecutor = (
  command: string,
  args: readonly string[],
  options: CommandExecOptions,
) => Promise<CommandExecResult>;

export type LifecycleEventName =
  | "workspace.opened"
  | "git.headChanged"
  | "git.indexChanged"
  | "task.completed";

export interface OrcaHostApi {
  readonly workspacePath?: string;
  updateStatusBarChip(chip: StatusBarChipModel): void;
  updateRightPanelCards(cards: RightPanelCards): void;
  openRightPanel?(): void;
  registerCommand?(id: string, handler: () => void | Promise<void>): { dispose(): void } | void;
  onLifecycleEvent?(
    event: LifecycleEventName,
    handler: () => void | Promise<void>,
  ): { dispose(): void } | void;
  onError?(message: string): void;
}
