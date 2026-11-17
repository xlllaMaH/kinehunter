import {
  Alert,
  Anchor,
  Badge,
  Button,
  Group,
  Loader,
  Paper,
  Progress,
  SimpleGrid,
  Stack,
  Table,
  Text,
  Title,
} from "@mantine/core";
import { Link } from "react-router-dom";

import { StatCard } from "../components/StatCard";
import {
  formatBytes,
  formatEta,
  formatInt,
  formatNumber,
  formatPercent,
} from "../format";
import { CHUNK_STATUS, JOB_STATUS, WORKER_STATUS, view } from "../labels";
import { JobControls } from "../jobs/JobControls";
import { useJob } from "../jobs/queries";
import { useStream } from "../stream/StreamContext";
import type { LiveJob, LiveWorker } from "../stream/types";

const count = (map: Record<string, number>, key: string) => map[key] ?? 0;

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

function Chunks({ chunks }: { chunks: Record<string, number> }) {
  const parts = ["leased", "pending", "done", "failed"]
    .filter((key) => count(chunks, key) > 0 || key === "leased")
    .map((key) => `${view(CHUNK_STATUS, key).label} ${formatInt(count(chunks, key))}`);
  return <>{parts.join(" · ")}</>;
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

        <SimpleGrid cols={{ base: 2, sm: 3, lg: 4 }} spacing="sm">
          <StatCard label="Скорость" value={`${formatNumber(job.ids_per_s)} id/с`} />
          <StatCard label="Осталось (ETA)" value={endless ? "—" : formatEta(job.eta_s)} />
          <StatCard
            label="Скачано"
            value={formatBytes(job.bytes)}
            hint={`${formatInt(job.files)} файлов, ${formatBytes(job.bytes_per_s)}/с`}
          />
          <StatCard label="Найдено" value={formatInt(job.found)} />
          <StatCard label="Не найдено" value={formatInt(count(job.items, "not_found"))} />
          <StatCard label="Закрыто (403)" value={formatInt(count(job.items, "forbidden"))} />
          <StatCard label="Ошибки" value={formatInt(count(job.items, "failed"))} />
          <StatCard label="Скачивается" value={formatInt(count(job.items, "downloading"))} />
          <StatCard
            label="В очереди на скачивание"
            value={formatInt(count(job.items, "download_queued"))}
          />
          <StatCard label="Блоки" value={<Chunks chunks={job.chunks} />} />
        </SimpleGrid>
      </Stack>
    </Paper>
  );
}

function WorkersCompact({ workers }: { workers: LiveWorker[] }) {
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
