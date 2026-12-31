import { renderRightPanelCards } from "./cards.js";
import { renderStatusChip } from "./statusChip.js";
import { SilentRefreshHook, type RefreshOutcome } from "./hooks.js";
import type {
  RightPanelCards,
  StatusBarChipModel,
  UiTone,
} from "./types.js";

type OrcaTone = "neutral" | "accent" | "success" | "warning" | "danger";
type OrcaIcon = "check" | "error" | "warning" | "gauge" | "info";

interface OrcaWorkerLike {
  readonly host: {
    call(method: string, params?: unknown): Promise<unknown>;
    has(method: string): boolean;
  };
  readonly panels: {
    handle(name: string, handler: (input: unknown) => unknown): { dispose(): void };
    post(event: string, payload?: unknown): void;
  };
  readonly commands: {
    register(commandId: string, handler: () => unknown): { dispose(): void };
  };
  readonly events: {
    on(event: string, handler: (payload: unknown) => unknown): { dispose(): void };
  };
  log(message: string): void;
}

export interface WorkerViewPayload {
  readonly chip: StatusBarChipModel;
  readonly cards: RightPanelCards;
  readonly refreshedAt: string;
}

// CHANGED Ignore completions from an earlier focus, including A -> B -> A.
let generation = 0;
let focusedId: string | null | undefined;
let activeHook: SilentRefreshHook | null = null;
let activeWorkspacePath: string | null = null;
let lastPayload: WorkerViewPayload | null = null;

function mapTone(tone: UiTone): OrcaTone {
  switch (tone) {
    case "success":
      return "success";
    case "danger":
      return "danger";
    case "warning":
      return "warning";
    case "info":
      return "accent";
    case "muted":
      return "neutral";
  }
}

function mapIcon(status: StatusBarChipModel["status"]): OrcaIcon {
  switch (status) {
    case "PASS":
      return "check";
    case "FAIL":
    case "BLOCKED":
      return "error";
    case "AUDIT_REQUIRED":
      return "warning";
    case "UNMEASURED":
      return "gauge";
  }
}

function toPayload(outcome: RefreshOutcome): WorkerViewPayload {
  return {
    chip: outcome.chip,
    cards: outcome.cards,
    refreshedAt: outcome.snapshot.refreshedAt,
  };
}

function syncStatusBar(orca: OrcaWorkerLike, chip: StatusBarChipModel): void {
  if (!orca.host.has("statusBar.update")) {
    return;
  }
  const text = chip.text.length > 64 ? `${chip.text.slice(0, 61)}...` : chip.text;
  const tooltip = chip.tooltip.length > 256 ? `${chip.tooltip.slice(0, 253)}...` : chip.tooltip;
  void orca.host
    .call("statusBar.update", {
      id: "status",
      text,
      icon: mapIcon(chip.status),
      tone: mapTone(chip.tone),
      tooltip,
      visible: true,
    })
    .catch((err: unknown) => {
      orca.log(`statusBar.update failed: ${err instanceof Error ? err.message : String(err)}`);
    });
}

function ensureHook(orca: OrcaWorkerLike, repoPath: string): SilentRefreshHook {
  if (activeHook && activeWorkspacePath === repoPath) {
    return activeHook;
  }
  activeHook?.dispose();
  activeWorkspacePath = repoPath;
  const hook = new SilentRefreshHook({
    repoPath,
    onUpdate: (chip, cards, snapshot) => {
      const payload: WorkerViewPayload = {
        chip,
        cards,
        refreshedAt: snapshot.refreshedAt,
      };
      lastPayload = payload;
      syncStatusBar(orca, chip);
      orca.panels.post("riglock.stateChanged", payload);
    },
    onError: (message) => {
      orca.log(message);
    },
  });
  activeHook = hook;
  return hook;
}

async function resolveWorkspacePath(orca: OrcaWorkerLike): Promise<string | null> {
  let id = focusedId;
  if (id === undefined && orca.host.has("workspace.readContext")) {
    const context = await orca.host.call("workspace.readContext") as { workspaceId?: string } | null;
    id = context?.workspaceId;
  }
  // CHANGED Both manual and silent refresh require an explicit focus.
  if (!id || !orca.host.has("workspace.list")) return null;
  const result = await orca.host.call("workspace.list") as {
    workspaces?: Array<{ id: string; path: string; hostId?: string | null }>;
  };
  const row = result?.workspaces?.find((w) => w.id === id);
  return row && (!row.hostId || row.hostId === "local") ? row.path : null;
}

function emptyView(): WorkerViewPayload {
  const snapshot = SilentRefreshHook.fallbackSnapshot("", "Waiting for focused workspace.");
  const chip = renderStatusChip(snapshot.check);
  return toPayload({ snapshot, chip, cards: renderRightPanelCards(snapshot) });
}

function clearView(orca: OrcaWorkerLike): WorkerViewPayload {
  activeHook?.dispose();
  activeHook = null;
  lastPayload = emptyView();
  syncStatusBar(orca, lastPayload.chip);
  orca.panels.post("riglock.stateChanged", lastPayload);
  return lastPayload;
}

export default function activate(orca: OrcaWorkerLike): void {
  const triggerRefresh = async (): Promise<WorkerViewPayload> => {
    const current = generation;
    const repoPath = await resolveWorkspacePath(orca).catch(() => null);
    if (current !== generation) return lastPayload ?? emptyView();
    if (!repoPath) return clearView(orca);
    const hook = ensureHook(orca, repoPath);
    const outcome = await hook.refresh();
    return hook === activeHook ? toPayload(outcome) : lastPayload ?? emptyView();
  };

  orca.panels.handle("riglock.getState", () => lastPayload ?? triggerRefresh());
  orca.panels.handle("riglock.refresh", () => triggerRefresh());
  orca.commands.register("refresh", async () => (await triggerRefresh()).chip.text);

  orca.events.on("workspace.changed", (event) => {
    const context = (event as { context?: { workspaceId?: string } } | null)?.context;
    focusedId = context?.workspaceId ?? null;
    generation++;
    clearView(orca);
    if (focusedId) void triggerRefresh().catch((err: unknown) => orca.log(String(err)));
  });

  orca.events.on("agent.status.changed", (event) => {
    const state = (event as { state?: unknown } | null)?.state;
    if (state === "done" && activeHook) {
      activeHook.triggerSilent();
    }
  });
}

export function deactivate(): void {
  generation++;
  focusedId = undefined;
  activeHook?.dispose();
  activeHook = null;
  activeWorkspacePath = null;
  lastPayload = null;
}
