import {
  Alert,
  Badge,
  Button,
  Group,
  Modal,
  Paper,
  Progress,
  SimpleGrid,
  Stack,
  Text,
  TextInput,
  Title,
} from "@mantine/core";
import { useDisclosure } from "@mantine/hooks";
import { useState } from "react";

import { Can } from "../auth/Can";
import { formatAgo, formatBytes, formatInt, formatNumber } from "../format";
import { WORKER_STATUS, view } from "../labels";
import { positive, toInt } from "../jobs/createBody";
import { useStream } from "../stream/StreamContext";
import type { LiveWorker } from "../stream/types";
import { useNow } from "../useNow";
import { usePatchWorker, useRotateToken, useWorkers } from "../workers/queries";

// Heartbeat приходит раз в несколько секунд; если молчит дольше, подсвечиваем
const HEARTBEAT_WARN_S = 15;

function Gauge({ label, percent, text }: { label: string; percent: number | null; text: string }) {
  return (
    <div>
      <Group justify="space-between" mb={2}>
        <Text size="xs" c="dimmed">
          {label}
        </Text>
        <Text size="xs">{text}</Text>
      </Group>
      <Progress value={percent ?? 0} size="sm" aria-label={label} />
    </div>
  );
}

const ratio = (used?: number | null, total?: number | null): number | null =>
  used == null || !total ? null : Math.min(100, (100 * used) / total);

function ThreadsForm({ worker }: { worker: LiveWorker }) {
  const patch = usePatchWorker(worker.id);
  const [value, setValue] = useState(String(worker.threads));
  const problem = positive("Потоки", value, true) ?? (value.trim() === "" ? "Введите число" : null);
  const changed = toInt(value) !== worker.threads;
  return (
    <Group align="flex-end" gap="xs" wrap="nowrap">
      <TextInput
        label="Потоки"
        inputMode="numeric"
        size="xs"
        w={90}
        value={value}
        error={problem}
        onChange={(e) => setValue(e.currentTarget.value)}
      />
      <Button
        size="xs"
        disabled={problem !== null || !changed}
        loading={patch.isPending}
        onClick={() => patch.mutate({ threads: toInt(value) })}
      >
        Применить
      </Button>
    </Group>
  );
}

function AgentCard({ worker, version }: { worker: LiveWorker; version: string | null }) {
  const now = useNow();
  const patch = usePatchWorker(worker.id);
  const rotate = useRotateToken(worker.id);
  const [confirming, { open, close }] = useDisclosure();
  const status = view(WORKER_STATUS, worker.status);
  const r = worker.resources;
  const disabled = worker.status === "disabled";
  const ago = worker.last_heartbeat ? (now - new Date(worker.last_heartbeat).getTime()) / 1000 : null;
  const late = ago === null || ago > HEARTBEAT_WARN_S;

  return (
    <Paper withBorder p="md" data-worker={worker.id}>
      <Stack gap="sm">
        <Group justify="space-between">
          <Group gap="xs">
            <Title order={4}>{worker.name}</Title>
            <Badge color={status.color} variant="light">
              {status.label}
            </Badge>
          </Group>
          {version && (
            <Text size="xs" c="dimmed">
              v{version}
            </Text>
          )}
        </Group>

        <Text size="sm" c={late && worker.status === "online" ? "red" : undefined} data-testid="heartbeat">
          Heartbeat: {formatAgo(worker.last_heartbeat, now)}
        </Text>

        <SimpleGrid cols={3} spacing="xs">
          <div>
            <Text size="xs" c="dimmed">
              Блоков в работе
            </Text>
            <Text fw={600}>{formatInt(worker.leased_chunks)}</Text>
          </div>
          <div>
            <Text size="xs" c="dimmed">
              Загрузок
            </Text>
            <Text fw={600}>{formatInt(worker.downloads)}</Text>
          </div>
          <div>
            <Text size="xs" c="dimmed">
              Потоков
            </Text>
            <Text fw={600}>{formatInt(worker.threads)}</Text>
          </div>
        </SimpleGrid>

        <Stack gap={6}>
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
            text={
              r?.disk_used == null
                ? "нет данных"
                : `занято ${formatBytes(r.disk_used)} из ${formatBytes(r.disk_total)}`
            }
          />
          <Text size="xs" c="dimmed">
            Свободно агенту: {formatBytes(r?.disk_free ?? worker.disk_free)}
            {r?.load_avg && <> · нагрузка {r.load_avg.map((x) => formatNumber(x)).join(" / ")}</>}
          </Text>
        </Stack>

        <Can min="operator">
          <Group justify="space-between" align="flex-end" wrap="wrap">
            <ThreadsForm key={worker.threads} worker={worker} />
            <Button
              size="xs"
              variant={disabled ? "filled" : "light"}
              color={disabled ? undefined : "orange"}
              loading={patch.isPending && patch.variables?.enabled !== undefined}
              onClick={() => patch.mutate({ enabled: disabled })}
            >
              {disabled ? "Включить" : "Отключить"}
            </Button>
          </Group>
        </Can>
        <Can min="admin">
          <Group>
            <Button size="xs" variant="default" onClick={open}>
              Сменить токен
            </Button>
          </Group>
          <Modal opened={confirming} onClose={close} title="Сменить токен агента?" centered>
            <Text size="sm">
              Агент {worker.name} получит новый токен со следующим heartbeat. Прежний токен
              проработает ещё несколько секунд.
            </Text>
            <Group justify="flex-end" mt="md">
              <Button variant="default" onClick={close}>
                Отмена
              </Button>
              <Button
                loading={rotate.isPending}
                onClick={() => {
                  close();
                  rotate.mutate();
                }}
              >
                Сменить
              </Button>
            </Group>
          </Modal>
        </Can>
      </Stack>
    </Paper>
  );
}

export function WorkersPage() {
  const { snapshot, status } = useStream();
  const workers = useWorkers();
  const versions = new Map((workers.data ?? []).map((w) => [w.id, w.version]));

  return (
    <Stack>
      <Title order={2}>Агенты</Title>
      {!snapshot && status === "offline" && <Alert color="red">Нет связи с сервером.</Alert>}
      {!snapshot && status !== "offline" && <Text c="dimmed">Ждём первые данные…</Text>}
      {snapshot && snapshot.workers.length === 0 && <Text c="dimmed">Агентов пока нет.</Text>}
      {snapshot && (
        <SimpleGrid cols={{ base: 1, md: 2, xl: 3 }}>
          {snapshot.workers.map((w) => (
            <AgentCard key={w.id} worker={w} version={versions.get(w.id) ?? null} />
          ))}
        </SimpleGrid>
      )}
    </Stack>
  );
}
