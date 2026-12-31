import { shortSha } from "./envelope.js";
import {
  CMD_OPEN_PANEL,
  CMD_REFRESH,
  CMD_REFRESH_AND_OPEN,
  STATUS_CHIP_ID,
  type ParsedEnvelopeResult,
  type RigLockDisplayStatus,
  type StatusBarChipModel,
  type UiTone,
} from "./types.js";

function toneForStatus(status: RigLockDisplayStatus): UiTone {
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

function iconForStatus(status: RigLockDisplayStatus): string {
  switch (status) {
    case "PASS":
      return "shield-check";
    case "FAIL":
      return "shield-x";
    case "BLOCKED":
      return "shield-alert";
    case "AUDIT_REQUIRED":
      return "shield-question";
    case "UNMEASURED":
      return "shield-off";
  }
}

export function renderStatusChip(result: ParsedEnvelopeResult): StatusBarChipModel {
  const status = result.displayStatus;
  const violationCount = result.envelope ? result.envelope.violations.length : 0;
  const headShort = result.envelope ? shortSha(result.envelope.head) : null;
  const suffix = violationCount > 0 ? ` (${violationCount})` : "";
  const text = `RigLock: ${status}${suffix}`;

  const tooltipLines = [`RigLock Gate: ${status}`];
  if (headShort) {
    tooltipLines.push(`HEAD: ${headShort}`);
  }
  if (result.envelope) {
    const checkCount = Object.keys(result.envelope.coverage).length;
    tooltipLines.push(`Checks: ${checkCount} | Violations: ${violationCount}`);
  }
  if (result.error) {
    tooltipLines.push(`Reason: ${result.error}`);
  }
  tooltipLines.push("Click to refresh and open RigLock panel.");

  return {
    id: STATUS_CHIP_ID,
    text,
    status,
    tone: toneForStatus(status),
    icon: iconForStatus(status),
    tooltip: tooltipLines.join("\n"),
    violationCount,
    headShort,
    primaryAction: {
      commandId: CMD_REFRESH_AND_OPEN,
      label: "Refresh & Open Panel",
    },
    secondaryActions: [
      { commandId: CMD_REFRESH, label: "Refresh Status" },
      { commandId: CMD_OPEN_PANEL, label: "Open Right Panel" },
    ],
  };
}
