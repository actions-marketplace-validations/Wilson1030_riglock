import type { CliClientOptions } from "./cliRunner.js";
import { SilentRefreshHook, type RefreshOutcome } from "./hooks.js";
import {
  CMD_OPEN_PANEL,
  CMD_REFRESH,
  CMD_REFRESH_AND_OPEN,
  PLUGIN_ID,
  type LifecycleEventName,
  type OrcaHostApi,
} from "./types.js";

export * from "./types.js";
export * from "./envelope.js";
export * from "./stateReader.js";
export * from "./statusChip.js";
export * from "./cards.js";
export * from "./cliRunner.js";
export * from "./hooks.js";

const LIFECYCLE_EVENTS: readonly LifecycleEventName[] = [
  "workspace.opened",
  "git.headChanged",
  "git.indexChanged",
  "task.completed",
];

export interface PluginInstance {
  readonly id: typeof PLUGIN_ID;
  readonly hook: SilentRefreshHook;
  refresh(): Promise<RefreshOutcome>;
  dispose(): void;
}

export interface ActivateOptions extends CliClientOptions {
  readonly repoPath?: string;
  readonly checksDir?: string;
  readonly maxTailBytes?: number;
  readonly maxTailLines?: number;
  readonly refreshOnActivate?: boolean;
}

export function activate(host: OrcaHostApi, options: ActivateOptions = {}): PluginInstance {
  const repoPath = options.repoPath ?? host.workspacePath ?? process.cwd();
  const disposables: Array<{ dispose(): void }> = [];

  const hook = new SilentRefreshHook({
    ...options,
    repoPath,
    onUpdate: (chip, cards) => {
      host.updateStatusBarChip(chip);
      host.updateRightPanelCards(cards);
    },
    onError: (message) => {
      host.onError?.(message);
    },
  });

  const track = (result: { dispose(): void } | void): void => {
    if (result && typeof result.dispose === "function") {
      disposables.push(result);
    }
  };

  if (host.registerCommand) {
    track(host.registerCommand(CMD_REFRESH, () => hook.refresh().then(() => undefined)));
    track(host.registerCommand(CMD_OPEN_PANEL, () => host.openRightPanel?.()));
    track(
      host.registerCommand(CMD_REFRESH_AND_OPEN, async () => {
        await hook.refresh();
        host.openRightPanel?.();
      }),
    );
  }

  if (host.onLifecycleEvent) {
    for (const event of LIFECYCLE_EVENTS) {
      track(host.onLifecycleEvent(event, () => hook.triggerSilent()));
    }
  }

  if (options.refreshOnActivate !== false) {
    hook.triggerSilent();
  }

  return {
    id: PLUGIN_ID,
    hook,
    refresh: () => hook.refresh(),
    dispose: () => {
      hook.dispose();
      for (const item of disposables) {
        item.dispose();
      }
      disposables.length = 0;
    },
  };
}

export function deactivate(instance: PluginInstance | null | undefined): void {
  instance?.dispose();
}
