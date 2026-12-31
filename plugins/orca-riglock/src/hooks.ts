import { renderRightPanelCards } from "./cards.js";
import { RigLockCliClient, type CliClientOptions } from "./cliRunner.js";
import { unmeasuredEnvelopeResult } from "./envelope.js";
import { readCheckTails } from "./stateReader.js";
import { renderStatusChip } from "./statusChip.js";
import type {
  PluginStateSnapshot,
  RightPanelCards,
  StatusBarChipModel,
} from "./types.js";

export interface SilentHookOptions extends CliClientOptions {
  readonly repoPath: string;
  readonly checksDir?: string;
  readonly maxTailBytes?: number;
  readonly maxTailLines?: number;
  readonly client?: RigLockCliClient;
  readonly onUpdate?: (
    chip: StatusBarChipModel,
    cards: RightPanelCards,
    snapshot: PluginStateSnapshot,
  ) => void;
  readonly onError?: (message: string) => void;
}

export interface RefreshOutcome {
  readonly snapshot: PluginStateSnapshot;
  readonly chip: StatusBarChipModel;
  readonly cards: RightPanelCards;
}

export class SilentRefreshHook {
  private readonly repoPath: string;
  private readonly checksDir: string | undefined;
  private readonly maxTailBytes: number | undefined;
  private readonly maxTailLines: number | undefined;
  private readonly env: NodeJS.ProcessEnv | undefined;
  private readonly client: RigLockCliClient;
  private readonly onUpdate: SilentHookOptions["onUpdate"];
  private readonly onError: SilentHookOptions["onError"];

  private inFlight: Promise<RefreshOutcome> | null = null;
  private pendingRerun = false;
  private disposed = false;
  private controller: AbortController | null = null;
  private lastOutcome: RefreshOutcome | null = null;

  constructor(options: SilentHookOptions) {
    this.repoPath = options.repoPath;
    this.checksDir = options.checksDir;
    this.maxTailBytes = options.maxTailBytes;
    this.maxTailLines = options.maxTailLines;
    this.env = options.env;
    this.client = options.client ?? new RigLockCliClient(options);
    this.onUpdate = options.onUpdate;
    this.onError = options.onError;
  }

  getLastOutcome(): RefreshOutcome | null {
    return this.lastOutcome;
  }

  async refresh(): Promise<RefreshOutcome> {
    if (this.disposed) {
      if (this.lastOutcome) {
        return this.lastOutcome;
      }
      const snapshot = SilentRefreshHook.fallbackSnapshot(this.repoPath, "Plugin hook is disposed.");
      return {
        snapshot,
        chip: renderStatusChip(snapshot.check),
        cards: renderRightPanelCards(snapshot),
      };
    }

    if (this.inFlight) {
      this.pendingRerun = true;
      return this.inFlight;
    }

    const promise = this.runLoop();
    this.inFlight = promise;
    try {
      return await promise;
    } finally {
      this.inFlight = null;
    }
  }

  triggerSilent(): void {
    void this.refresh().catch((err: unknown) => {
      const msg = err instanceof Error ? err.message : String(err);
      this.onError?.(`RigLock silent refresh failed: ${msg}`);
    });
  }

  dispose(): void {
    this.disposed = true;
    this.pendingRerun = false;
    this.controller?.abort();
    this.controller = null;
  }

  private async runLoop(): Promise<RefreshOutcome> {
    let outcome = await this.executeOnce();
    while (this.pendingRerun && !this.disposed) {
      this.pendingRerun = false;
      outcome = await this.executeOnce();
    }
    return outcome;
  }

  private async executeOnce(): Promise<RefreshOutcome> {
    const controller = new AbortController();
    this.controller = controller;
    const signal = controller.signal;

    let snapshot: PluginStateSnapshot;
    try {
      const [check, stats, hotspots, packs, claims, land, tails] = await Promise.all([
        this.client.check(this.repoPath, signal),
        this.client.stats(this.repoPath, signal),
        this.client.hotspots(this.repoPath, 5, signal),
        this.client.packs(this.repoPath, signal),
        this.client.claims(this.repoPath, signal),
        this.client.landQueue(this.repoPath, signal),
        readCheckTails(this.repoPath, {
          checksDir: this.checksDir,
          env: this.env,
          maxBytes: this.maxTailBytes,
          maxLines: this.maxTailLines,
        }),
      ]);

      snapshot = {
        repoPath: this.repoPath,
        refreshedAt: new Date().toISOString(),
        check,
        stats,
        hotspots,
        packs,
        claims,
        land,
        tails,
      };
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      this.onError?.(`RigLock refresh error: ${msg}`);
      snapshot = SilentRefreshHook.fallbackSnapshot(this.repoPath, msg);
    } finally {
      if (this.controller === controller) {
        this.controller = null;
      }
    }

    const chip = renderStatusChip(snapshot.check);
    const cards = renderRightPanelCards(snapshot);
    const outcome: RefreshOutcome = { snapshot, chip, cards };
    if (!this.disposed) {
      this.lastOutcome = outcome;
      this.onUpdate?.(chip, cards, snapshot);
    }
    return outcome;
  }

  static fallbackSnapshot(repoPath: string, reason: string): PluginStateSnapshot {
    return {
      repoPath,
      refreshedAt: new Date().toISOString(),
      check: unmeasuredEnvelopeResult(reason),
      stats: {
        ok: false,
        window: null,
        generatedAt: null,
        ledgerVerified: null,
        firstPassRate: null,
        recurrenceRate: null,
        gateCatchRate: null,
        medianCheckMs: null,
        error: reason,
      },
      hotspots: { ok: false, commitsAnalyzed: 0, hotspots: [], error: reason },
      packs: { ok: false, packs: [], error: reason },
      claims: { ok: false, claims: [], error: reason },
      land: { ok: false, entries: [], error: reason },
      tails: {
        events: {
          exists: false,
          path: "",
          entries: [],
          malformedLines: 0,
          truncated: false,
          error: reason,
        },
        failures: {
          exists: false,
          path: "",
          entries: [],
          malformedLines: 0,
          truncated: false,
          error: reason,
        },
      },
    };
  }
}
