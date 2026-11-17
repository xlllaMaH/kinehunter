import {
  Alert,
  Anchor,
  Badge,
  Button,
  Group,
  Loader,
  Paper,
  Progress,
  Stack,
  Table,
  Text,
  Title,
} from "@mantine/core";
import { useMediaQuery } from "@mantine/hooks";
import { Link } from "react-router-dom";

import { JobStats } from "../components/JobStats";
import { formatBytes, formatInt, formatNumber, formatPercent } from "../format";
import { JOB_STATUS, WORKER_STATUS, view } from "../labels";
import { JobControls } from "../jobs/JobControls";
import { useJob } from "../jobs/queries";
import { useStream } from "../stream/StreamContext";
import type { LiveJob, LiveWorker } from "../stream/types";

function JobRange({ jobId }: { jobId: number }) {
  const { data } = useJob(jobId);
  if (!data) return null;
  const end = data.range_end === null ? "без конца" : formatInt(data.range_end);
  return (
    <Text size="sm" c="dimmed">
      Диапазон: {formatInt(data.range_start)} — {end}
    </Text>
  );
}

function LiveJobCard({ job }: { job: LiveJob }) {
  const status = view(JOB_STATUS, job.status);
  const endless = job.ids_total === null;
  return (
    <Paper withBorder p="md" data-job={job.id}>
      <Stack gap="sm">
        <Group justify="space-between" align="flex-start">
          <Stack gap={2}>
            <Group gap="xs">
              <Anchor component={Link} to={`/jobs/${job.id}`} fw={600} fz="lg">
                {job.name}
              </Anchor>
              <Badge color={status.color} variant="light">
                {status.label}
              </Badge>
            </Group>
            <JobRange jobId={job.id} />
          </Stack>
          <JobControls jobId={job.id} jobName={job.name} status={job.status} />
        </Group>

        <div>
          <Group justify="space-between" mb={4}>
            <Text size="sm">
              {endless
                ? `Проверено id: ${formatInt(job.ids_processed)}`
                : `${formatInt(job.ids_processed)} из ${formatInt(job.ids_total)}`}
            </Text>
            <Text size="sm" fw={600}>
              {formatPercent(job.percent)}
            </Text>
          </Group>
          <Progress
            value={endless ? 100 : (job.percent ?? 0)}
            animated={endless && job.status === "running"}
            striped={endless}
            aria-label="Прогресс задания"
          />
        </div>

        <JobStats job={job} />
      </Stack>
    </Paper>
  );
}

function WorkersCompact({ workers }: { workers: LiveWorker[] }) {
  // На телефоне вместо таблицы с боковой прокруткой простые карточки
  const phone = useMediaQuery("(max-width: 47.99em)", false);
  if (phone) {
    return (
      <Stack gap="xs">
        {workers.map((w) => {
          const status = view(WORKER_STATUS, w.status);
          const cpu = w.resources?.cpu_percent;
          return (
            <Paper key={w.id} withBorder p="sm" data-worker-card={w.id}>
              <Group justify="space-between" wrap="nowrap">
                <Text fw={600}>{w.name}</Text>
                <Badge color={status.color} variant="light">
                  {status.label}
                </Badge>
              </Group>
              <Text size="xs" c="dimmed">
                CPU {cpu == null ? "—" : `${formatNumber(cpu)}%`} · свободно{" "}
                {formatBytes(w.resources?.disk_free ?? w.disk_free)} · потоков {formatInt(w.threads)} ·
                загрузок {formatInt(w.downloads)}
              </Text>
            </Paper>
          );
        })}
      </Stack>
    );
  }
  return (
    <Table.ScrollContainer minWidth={520}>
      <Table verticalSpacing="xs" highlightOnHover>
        <Table.Thead>
          <Table.Tr>
            <Table.Th>Агент</Table.Th>
            <Table.Th>Статус</Table.Th>
            <Table.Th ta="right">CPU</Table.Th>
            <Table.Th ta="right">Диск свободно</Table.Th>
            <Table.Th ta="right">Потоки</Table.Th>
            <Table.Th ta="right">Загрузки</Table.Th>
          </Table.Tr>
        </Table.Thead>
        <Table.Tbody>
          {workers.map((w) => {
            const status = view(WORKER_STATUS, w.status);
            const free = w.resources?.disk_free ?? w.disk_free;
            return (
              <Table.Tr key={w.id}>
                <Table.Td>{w.name}</Table.Td>
                <Table.Td>
                  <Badge color={status.color} variant="light">
                    {status.label}
                  </Badge>
                </Table.Td>
                <Table.Td ta="right">
                  {w.resources?.cpu_percent == null
                    ? "—"
                    : `${formatNumber(w.resources.cpu_percent)}%`}
                </Table.Td>
                <Table.Td ta="right">{formatBytes(free)}</Table.Td>
                <Table.Td ta="right">{formatInt(w.threads)}</Table.Td>
                <Table.Td ta="right">{formatInt(w.downloads)}</Table.Td>
              </Table.Tr>
            );
          })}
        </Table.Tbody>
      </Table>
    </Table.ScrollContainer>
  );
}

export function DashboardPage() {
  const { status, snapshot } = useStream();

  return (
    <Stack>
      <Title order={2}>Дашборд</Title>

      {!snapshot && status !== "offline" && (
        <Group>
          <Loader size="sm" />
          <Text c="dimmed">Ждём первые данные…</Text>
        </Group>
      )}
      {!snapshot && status === "offline" && (
        <Alert color="red">Нет связи с сервером. Пробуем подключиться снова.</Alert>
      )}

      {snapshot && (
        <>
          {snapshot.jobs.length === 0 ? (
            <Paper withBorder p="md">
              <Group justify="space-between">
                <Text>Сейчас нет активных заданий.</Text>
                <Button component={Link} to="/jobs" variant="light">
                  К заданиям
                </Button>
              </Group>
            </Paper>
          ) : (
            snapshot.jobs.map((job) => <LiveJobCard key={job.id} job={job} />)
          )}

          <Paper withBorder p="md">
            <Group justify="space-between" mb="xs">
              <Title order={4}>Агенты</Title>
              <Text size="sm" c="dimmed" data-testid="workers-online">
                онлайн {formatInt(snapshot.totals.workers_online)} из{" "}
                {formatInt(snapshot.workers.length)}
              </Text>
            </Group>
            <WorkersCompact workers={snapshot.workers} />
          </Paper>
        </>
      )}
    </Stack>
  );
}
