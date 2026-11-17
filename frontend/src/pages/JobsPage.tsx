import {
  Anchor,
  Badge,
  Button,
  Card,
  Group,
  Pagination,
  Progress,
  Select,
  Stack,
  Table,
  Text,
  Title,
} from "@mantine/core";
import { useDisclosure } from "@mantine/hooks";
import { useState } from "react";
import { Link, useNavigate } from "react-router-dom";

import { Can } from "../auth/Can";
import { formatDateTime, formatInt, formatPercent } from "../format";
import { JOB_STATUS, view } from "../labels";
import { CreateJobModal } from "../jobs/CreateJobModal";
import { DeleteJobButton } from "../jobs/DeleteJobButton";
import { JobControls } from "../jobs/JobControls";
import { JOBS_PAGE_SIZE, useJobs } from "../jobs/queries";
import type { JobDetail } from "../jobs/queries";
import { useStream } from "../stream/StreamContext";

interface Row {
  job: JobDetail;
  status: string;
  percent: number | null;
  processed: number;
}

const statusOptions = Object.entries(JOB_STATUS).map(([value, v]) => ({ value, label: v.label }));

function rangeText(job: JobDetail): string {
  const end = job.range_end === null ? "∞" : formatInt(job.range_end);
  return `${formatInt(job.range_start)} — ${end}`;
}

export function JobsPage() {
  const navigate = useNavigate();
  const [status, setStatus] = useState<string | null>(null);
  const [page, setPage] = useState(0);
  const [creating, { open, close }] = useDisclosure();
  const { data, isLoading, error } = useJobs(status, page);
  const { snapshot } = useStream();

  // Активные задания берём из живого потока: у них статус и прогресс свежее, чем у списка
  const live = new Map((snapshot?.jobs ?? []).map((j) => [j.id, j]));
  const rows: Row[] = (data?.items ?? []).map((job) => {
    const l = live.get(job.id);
    return {
      job,
      status: l?.status ?? job.status,
      percent: l ? l.percent : job.progress.percent,
      processed: l ? l.ids_processed : job.progress.ids_processed,
    };
  });
  const pages = data ? Math.max(1, Math.ceil(data.total / JOBS_PAGE_SIZE)) : 1;

  return (
    <Stack>
      <Group justify="space-between">
        <Title order={2}>Задания</Title>
        <Can min="operator">
          <Button onClick={open}>Новое задание</Button>
        </Can>
      </Group>

      <Select
        aria-label="Фильтр по статусу"
        placeholder="Все статусы"
        data={statusOptions}
        value={status}
        onChange={(v) => {
          setStatus(v);
          setPage(0);
        }}
        clearable
        w={{ base: "100%", sm: 260 }}
      />

      {error && <Text c="red">Не удалось загрузить список заданий</Text>}
      {isLoading && <Text c="dimmed">Загрузка…</Text>}
      {data && rows.length === 0 && <Text c="dimmed">Заданий нет.</Text>}

      {rows.length > 0 && (
        <>
          {/* Таблица на широком экране, карточки на телефоне */}
          <Table.ScrollContainer minWidth={760} visibleFrom="sm">
            <Table verticalSpacing="sm" highlightOnHover>
              <Table.Thead>
                <Table.Tr>
                  <Table.Th>Название</Table.Th>
                  <Table.Th>Статус</Table.Th>
                  <Table.Th>Диапазон</Table.Th>
                  <Table.Th miw={180}>Прогресс</Table.Th>
                  <Table.Th>Создано</Table.Th>
                  <Table.Th>Действия</Table.Th>
                </Table.Tr>
              </Table.Thead>
              <Table.Tbody>
                {rows.map(({ job, status: st, percent, processed }) => (
                  <Table.Tr key={job.id} data-job-row={job.id}>
                    <Table.Td>
                      <Anchor component={Link} to={`/jobs/${job.id}`}>
                        {job.name}
                      </Anchor>
                    </Table.Td>
                    <Table.Td>
                      <Badge color={view(JOB_STATUS, st).color} variant="light">
                        {view(JOB_STATUS, st).label}
                      </Badge>
                    </Table.Td>
                    <Table.Td>{rangeText(job)}</Table.Td>
                    <Table.Td>
                      <Progress value={percent ?? 0} size="sm" mb={4} />
                      <Text size="xs" c="dimmed">
                        {percent === null
                          ? `проверено ${formatInt(processed)}`
                          : `${formatPercent(percent)} · ${formatInt(processed)}`}
                      </Text>
                    </Table.Td>
                    <Table.Td>{formatDateTime(job.created_at)}</Table.Td>
                    <Table.Td>
                      <Group gap="xs" wrap="nowrap">
                        <JobControls jobId={job.id} jobName={job.name} status={st} size="xs" />
                        <DeleteJobButton jobId={job.id} jobName={job.name} status={st} size="xs" />
                      </Group>
                    </Table.Td>
                  </Table.Tr>
                ))}
              </Table.Tbody>
            </Table>
          </Table.ScrollContainer>

          <Stack hiddenFrom="sm">
            {rows.map(({ job, status: st, percent, processed }) => (
              <Card key={job.id} withBorder data-job-card={job.id}>
                <Group justify="space-between" mb="xs" wrap="nowrap">
                  <Anchor component={Link} to={`/jobs/${job.id}`} fw={600}>
                    {job.name}
                  </Anchor>
                  <Badge color={view(JOB_STATUS, st).color} variant="light">
                    {view(JOB_STATUS, st).label}
                  </Badge>
                </Group>
                <Text size="sm" c="dimmed">
                  {rangeText(job)} · {formatDateTime(job.created_at)}
                </Text>
                <Progress value={percent ?? 0} size="sm" my="xs" />
                <Text size="xs" c="dimmed" mb="xs">
                  {percent === null
                    ? `проверено ${formatInt(processed)}`
                    : `${formatPercent(percent)} · ${formatInt(processed)}`}
                </Text>
                <Group gap="xs">
                  <JobControls jobId={job.id} jobName={job.name} status={st} size="xs" />
                  <DeleteJobButton jobId={job.id} jobName={job.name} status={st} size="xs" />
                </Group>
              </Card>
            ))}
          </Stack>

          {pages > 1 && (
            <Pagination total={pages} value={page + 1} onChange={(p) => setPage(p - 1)} />
          )}
        </>
      )}

      <CreateJobModal
        opened={creating}
        onClose={close}
        onCreated={(id) => void navigate(`/jobs/${id}`)}
      />
    </Stack>
  );
}
