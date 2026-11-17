import { Badge, Box, Button, Group, Paper, Stack, Text } from "@mantine/core";

import { formatAgo, formatBytes, formatNumber } from "../format";
import { WORKER_STATUS, view } from "../labels";
import type { LiveWorker } from "../stream/types";
import { useNow } from "../useNow";
import { accentFor } from "./accent";
import { Gauge, ratio } from "./Gauge";

// Heartbeat приходит раз в несколько секунд; если молчит дольше, подсвечиваем
const HEARTBEAT_WARN_S = 15;

/** Короткая карточка агента: имя, heartbeat и три показателя. Всё остальное в «Подробнее». */
export function AgentCard({ worker, onDetails }: { worker: LiveWorker; onDetails: () => void }) {
  const now = useNow();
  const status = view(WORKER_STATUS, worker.status);
  const accent = accentFor(worker.status);
  const r = worker.resources;
  const ago = worker.last_heartbeat ? (now - new Date(worker.last_heartbeat).getTime()) / 1000 : null;
  const late = ago === null || ago > HEARTBEAT_WARN_S;

  return (
    <Paper withBorder p="md" data-worker={worker.id} style={{ borderLeft: `3px solid ${accent}` }}>
      <Stack gap="md">
        <Group justify="space-between" wrap="nowrap">
          <Group gap={8} wrap="nowrap" style={{ minWidth: 0 }}>
            <Box w={9} h={9} style={{ borderRadius: "50%", background: accent, flexShrink: 0 }} aria-hidden />
            <Text fw={600} fz="lg" lineClamp={1} component="h3">
              {worker.name}
            </Text>
            {worker.status !== "online" && (
              <Badge color={status.color} variant="light" size="sm">
                {status.label}
              </Badge>
            )}
          </Group>
          <Button variant="default" size="compact-sm" onClick={onDetails} aria-label={`Подробнее: ${worker.name}`}>
            Подробнее
          </Button>
        </Group>

        <Text size="sm" c={late && worker.status === "online" ? "red" : "dimmed"} data-testid="heartbeat">
          Heartbeat: {formatAgo(worker.last_heartbeat, now)}
        </Text>

        <Stack gap="sm">
          <Gauge
            label="CPU"
            percent={r?.cpu_percent ?? null}
            text={r?.cpu_percent == null ? "нет данных" : `${formatNumber(r.cpu_percent)}%`}
          />
          <Gauge
            label="Память"
            percent={ratio(r?.memory_used, r?.memory_total)}
            text={r?.memory_used == null ? "нет данных" : `${formatBytes(r.memory_used)} из ${formatBytes(r.memory_total)}`}
          />
          <Gauge
            label="Диск"
            percent={ratio(r?.disk_used, r?.disk_total)}
            text={r?.disk_used == null ? "нет данных" : `занято ${formatBytes(r.disk_used)} из ${formatBytes(r.disk_total)}`}
          />
        </Stack>
      </Stack>
    </Paper>
  );
}
