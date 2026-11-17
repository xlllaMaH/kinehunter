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
  Text,
  Title,
} from "@mantine/core";
import { Link } from "react-router-dom";

import { JobStats } from "../components/JobStats";
import { WorkerActivity } from "../components/WorkerActivity";
import { formatInt, formatPercent } from "../format";
import { JOB_STATUS, view } from "../labels";
import { JobControls } from "../jobs/JobControls";
import { useJob } from "../jobs/queries";
import { useStream } from "../stream/StreamContext";
import type { LiveJob } from "../stream/types";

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

          <WorkerActivity workers={snapshot.workers} online={snapshot.totals.workers_online} />
        </>
      )}
    </Stack>
  );
}
