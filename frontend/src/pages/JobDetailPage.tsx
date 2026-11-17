import { Alert, Anchor, Badge, Group, Paper, Progress, Stack, Table, Tabs, Text, Title } from "@mantine/core";
import { Link, useNavigate, useParams, useSearchParams } from "react-router-dom";

import { JobStats } from "../components/JobStats";
import { formatDateTime, formatInt, formatPercent } from "../format";
import { CHUNK_STATUS, ITEM_STATUS, JOB_STATUS, view } from "../labels";
import { JobAgentsTab } from "../jobs/JobAgentsTab";
import { DeleteJobButton } from "../jobs/DeleteJobButton";
import { JobControls } from "../jobs/JobControls";
import { LimitsForm } from "../jobs/LimitsForm";
import { useJob } from "../jobs/queries";
import type { JobDetail } from "../jobs/queries";
import { EventsView } from "../logs/EventsView";
import { ResultsView } from "../results/ResultsView";
import { useStream } from "../stream/StreamContext";

const TABS = ["overview", "results", "events", "agents"] as const;
type Tab = (typeof TABS)[number];

function CountsTable({ title, counts, labels }: { title: string; counts: Record<string, number>; labels: Record<string, { label: string }> }) {
  const entries = Object.entries(counts).filter(([, n]) => n > 0);
  if (entries.length === 0) return null;
  return (
    <Paper withBorder p="sm">
      <Text fw={600} mb="xs">
        {title}
      </Text>
      <Table verticalSpacing={4}>
        <Table.Tbody>
          {entries.map(([status, n]) => (
            <Table.Tr key={status}>
              <Table.Td>{labels[status]?.label ?? status}</Table.Td>
              <Table.Td ta="right">{formatInt(n)}</Table.Td>
            </Table.Tr>
          ))}
        </Table.Tbody>
      </Table>
    </Paper>
  );
}

function Overview({ job }: { job: JobDetail }) {
  const { snapshot } = useStream();
  const live = snapshot?.jobs.find((j) => j.id === job.id);
  const percent = live ? live.percent : job.progress.percent;
  const processed = live ? live.ids_processed : job.progress.ids_processed;
  const total = live ? live.ids_total : job.progress.ids_total;

  return (
    <Stack>
      <Paper withBorder p="md">
        <Group justify="space-between" mb={4}>
          <Text size="sm">
            {total === null
              ? `Проверено id: ${formatInt(processed)}`
              : `${formatInt(processed)} из ${formatInt(total)}`}
          </Text>
          <Text size="sm" fw={600}>
            {formatPercent(percent)}
          </Text>
        </Group>
        <Progress value={total === null ? 100 : (percent ?? 0)} striped={total === null} />
        <Text size="sm" c="dimmed" mt="sm">
          Диапазон: {formatInt(job.range_start)} — {job.range_end === null ? "без конца" : formatInt(job.range_end)}
          {" · "}блок {formatInt(job.chunk_size)} id
          {" · "}создано {formatDateTime(job.created_at)}
          {job.started_at && <> · запущено {formatDateTime(job.started_at)}</>}
          {job.finished_at && <> · завершено {formatDateTime(job.finished_at)}</>}
        </Text>
      </Paper>

      {live ? (
        <JobStats job={live} />
      ) : (
        <>
          <Text size="sm" c="dimmed">
            Задание сейчас не активно: скорость и ETA не считаются, ниже итоговые счётчики.
          </Text>
          <Group align="flex-start" grow>
            <CountsTable title="Результаты по статусам" counts={job.progress.items} labels={ITEM_STATUS} />
            <CountsTable title="Блоки" counts={job.progress.chunks} labels={CHUNK_STATUS} />
          </Group>
        </>
      )}

      <Paper withBorder p="md">
        <LimitsForm key={JSON.stringify(job.limits)} job={job} />
      </Paper>
    </Stack>
  );
}

export function JobDetailPage() {
  const params = useParams();
  const navigate = useNavigate();
  const id = Number(params.id);
  const [search, setSearch] = useSearchParams();
  const tab: Tab = (TABS as readonly string[]).includes(search.get("tab") ?? "")
    ? (search.get("tab") as Tab)
    : "overview";
  const valid = Number.isInteger(id) && id > 0;
  const { data: job, isLoading, error } = useJob(id, valid);
  const { snapshot } = useStream();

  if (!valid) return <Text>Задание не найдено</Text>;
  if (isLoading) return <Text c="dimmed">Загрузка…</Text>;
  if (error || !job) {
    return (
      <Stack>
        <Anchor component={Link} to="/jobs">
          ← Все задания
        </Anchor>
        <Alert color="red">Не удалось загрузить задание (возможно, его нет).</Alert>
      </Stack>
    );
  }

  const status = snapshot?.jobs.find((j) => j.id === job.id)?.status ?? job.status;
  const statusView = view(JOB_STATUS, status);

  return (
    <Stack>
      <Anchor component={Link} to="/jobs" size="sm">
        ← Все задания
      </Anchor>
      <Group justify="space-between" align="flex-start">
        <Group gap="sm">
          <Title order={2}>{job.name}</Title>
          <Badge color={statusView.color} variant="light" size="lg">
            {statusView.label}
          </Badge>
        </Group>
        <Group gap="xs">
          <JobControls jobId={job.id} jobName={job.name} status={status} />
          <DeleteJobButton
            jobId={job.id}
            jobName={job.name}
            status={status}
            onDeleted={() => void navigate("/jobs")}
          />
        </Group>
      </Group>

      <Tabs
        value={tab}
        onChange={(value) => setSearch(value && value !== "overview" ? { tab: value } : {}, { replace: true })}
      >
        <Tabs.List>
          <Tabs.Tab value="overview">Обзор</Tabs.Tab>
          <Tabs.Tab value="results">Результаты</Tabs.Tab>
          <Tabs.Tab value="events">События</Tabs.Tab>
          <Tabs.Tab value="agents">Агенты</Tabs.Tab>
        </Tabs.List>
        <Tabs.Panel value="overview" pt="md">
          <Overview job={job} />
        </Tabs.Panel>
        <Tabs.Panel value="results" pt="md">
          <ResultsView jobId={job.id} jobStatus={status} />
        </Tabs.Panel>
        <Tabs.Panel value="events" pt="md">
          <EventsView jobId={job.id} />
        </Tabs.Panel>
        <Tabs.Panel value="agents" pt="md">
          <JobAgentsTab job={job} />
        </Tabs.Panel>
      </Tabs>
    </Stack>
  );
}
