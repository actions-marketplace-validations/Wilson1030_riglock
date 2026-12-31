import {
  atom,
  Badge,
  Button,
  Card,
  Heading,
  plugin,
  read,
  Row,
  set,
  Stack,
  Text,
  type PanelContext,
  type Tone,
} from "orca";
import type {
  GateAcceptanceCardModel,
  GateHealthCardModel,
  KpisCardModel,
  RatchetHotspotsCardModel,
  RightPanelCards,
  StatusBarChipModel,
  UiTone,
} from "./types";

interface WorkerPayload {
  chip: StatusBarChipModel;
  cards: RightPanelCards;
  refreshedAt: string;
}

const stateAtom = atom<WorkerPayload | null>(null);
const loadingAtom = atom<boolean>(false);

function toTone(tone: UiTone): Tone {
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

async function refresh(): Promise<void> {
  set(loadingAtom, true);
  try {
    const payload = (await plugin.request("riglock.refresh")) as WorkerPayload;
    if (payload && payload.chip && Array.isArray(payload.cards)) {
      set(stateAtom, payload);
    }
  } finally {
    set(loadingAtom, false);
  }
}

export function setup(ctx: PanelContext): void {
  ctx.subscriptions.push(
    plugin.on("riglock.stateChanged", (payload: unknown) => {
      const next = payload as WorkerPayload | null;
      if (next && next.chip && Array.isArray(next.cards)) {
        set(stateAtom, next);
      }
    }),
  );
  void plugin
    .request("riglock.getState")
    .then((payload: unknown) => {
      const next = payload as WorkerPayload | null;
      if (next && next.chip && Array.isArray(next.cards)) {
        set(stateAtom, next);
      }
    })
    .catch(() => undefined);
}

function GateCard(props: { card: GateAcceptanceCardModel }) {
  const { card } = props;
  return (
    <Card title={card.title}>
      <Stack gap="xs">
        <Row justify="between">
          <Badge tone={toTone(card.tone)}>{card.status}</Badge>
          <Text muted size="xs">
            {card.headShort ? `HEAD ${card.headShort}` : "HEAD n/a"}
          </Text>
        </Row>
        <Text size="xs">
          Coverage: {card.coverage.pass} pass / {card.coverage.fail} fail / {card.coverage.skipped} skipped / {card.coverage.missing} missing
        </Text>
        <Row gap="xs" wrap>
          <Badge tone={toTone(card.landBadge.tone)}>
            {card.landBadge.label}: {card.landBadge.value}
          </Badge>
          <Badge tone={toTone(card.claimBadge.tone)}>
            {card.claimBadge.label}: {card.claimBadge.value}
          </Badge>
        </Row>
        <Text muted size="xs">
          Acceptance: {card.acceptance.mode}
          {card.acceptance.risk ? ` | Risk: ${card.acceptance.risk}` : ""}
        </Text>
        {card.error ? (
          <Text tone="danger" size="xs">
            {card.error}
          </Text>
        ) : null}
      </Stack>
    </Card>
  );
}

function KpisCard(props: { card: KpisCardModel }) {
  const { card } = props;
  return (
    <Card title={card.title}>
      <Stack gap="xs">
        <Row justify="between">
          <Badge tone={toTone(card.integrityBadge.tone)}>{card.integrityBadge.value}</Badge>
          <Text muted size="xs">
            {card.window ? `Window ${card.window}` : "Window n/a"}
          </Text>
        </Row>
        {card.metrics.map((m) => (
          <Row key={m.id} justify="between">
            <Text size="xs">{m.label}</Text>
            <Badge tone={toTone(m.tone)}>{m.formatted}</Badge>
          </Row>
        ))}
      </Stack>
    </Card>
  );
}

function RatchetHotspotsCard(props: { card: RatchetHotspotsCardModel }) {
  const { card } = props;
  return (
    <Card title={card.title}>
      <Stack gap="xs">
        <Row justify="between">
          <Badge tone={toTone(card.alertTone)}>
            needs_gate: {card.needsGateCount}
          </Badge>
          <Text muted size="xs">
            {card.commitsAnalyzed} commits
          </Text>
        </Row>
        {card.hotspots.length === 0 ? (
          <Text muted size="xs">
            No hotspots recorded.
          </Text>
        ) : (
          card.hotspots.map((h) => (
            <Row key={h.path} justify="between">
              <Text size="xs" truncate>
                {h.path}
              </Text>
              <Text muted size="xs">
                {h.riskScore.toFixed(1)}
              </Text>
            </Row>
          ))
        )}
      </Stack>
    </Card>
  );
}

function GateHealthCard(props: { card: GateHealthCardModel }) {
  const { card } = props;
  return (
    <Card title={card.title}>
      <Stack gap="xs">
        <Row justify="between">
          <Badge tone={toTone(card.integrityBadge.tone)}>{card.integrityBadge.value}</Badge>
          <Text muted size="xs">
            {card.enforceCount} enforce / {card.shadowCount} shadow
          </Text>
        </Row>
        <Text size="xs">
          Events: {card.eventHealth.passed} pass / {card.eventHealth.failed} fail / {card.eventHealth.overrides} override
        </Text>
      </Stack>
    </Card>
  );
}

export default function Panel() {
  const data = read(stateAtom);
  const loading = read(loadingAtom);
  return (
    <Stack gap="sm">
      <Row justify="between">
        <Heading level={2}>RigLock</Heading>
        <Button size="xs" variant="outline" icon="refresh" disabled={loading} onPress={refresh}>
          {loading ? "Refreshing..." : "Refresh"}
        </Button>
      </Row>
      {data === null ? (
        <Text muted size="xs">
          Waiting for RigLock status...
        </Text>
      ) : (
        <Stack gap="sm">
          <GateCard card={data.cards[0]} />
          <KpisCard card={data.cards[1]} />
          <RatchetHotspotsCard card={data.cards[2]} />
          <GateHealthCard card={data.cards[3]} />
        </Stack>
      )}
    </Stack>
  );
}
