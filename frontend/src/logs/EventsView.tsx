import { Card, Group, MultiSelect, Pagination, Select, SimpleGrid, Stack, Table, Text, TextInput } from "@mantine/core";
import { useDebouncedValue } from "@mantine/hooks";
import { useState } from "react";

import { useWorkers } from "../workers/queries";
import { Details, LEVEL_OPTIONS, LevelBadge, RESULT_OPTIONS, ResultBadge, Time, TimeRangeFields, TotalLine } from "./common";
import { useEvents } from "./queries";
import { EMPTY_EVENT_FILTERS, LOG_PAGE_SIZE, numberProblem } from "./queryBuild";
import type { EventFilters } from "./queryBuild";
import type { EventOut } from "./queries";

function message(e: EventOut): string {
  return [e.error_code, e.message].filter(Boolean).join(": ");
}

/** Журнал событий одного задания с фильтрами. */
export function EventsView({ jobId }: { jobId: number }) {
  const [filters, setFilters] = useState<EventFilters>(EMPTY_EVENT_FILTERS);
  const [page, setPage] = useState(0);
  const [debounced] = useDebouncedValue(filters, 400);  const { data, isLoading, error } = useEvents(jobId, debounced, page);
  const workers = useWorkers();
  const names = new Map((workers.data ?? []).map((w) => [w.id, w.name]));
  const update = (patch: Partial<EventFilters>) => {
    setFilters((f) => ({ ...f, ...patch }));
    setPage(0);
  };
  const pages = data ? Math.max(1, Math.ceil(data.total / LOG_PAGE_SIZE)) : 1;

  return (
    <Stack>
      <SimpleGrid cols={{ base: 1, sm: 2, lg: 3 }}>
        <MultiSelect label="Уровень" placeholder="Все" data={LEVEL_OPTIONS} value={filters.levels} onChange={(levels) => update({ levels })} clearable />
        <MultiSelect label="Результат" placeholder="Все" data={RESULT_OPTIONS} value={filters.results} onChange={(results) => update({ results })} clearable />
        <TextInput label="Операция" placeholder="например chunk.complete" value={filters.operation} onChange={(e) => update({ operation: e.currentTarget.value })} />
        <Select
          label="Агент"
          placeholder="Все"
          data={(workers.data ?? []).map((w) => ({ value: String(w.id), label: w.name }))}
          value={filters.workerId || null}
          onChange={(v) => update({ workerId: v ?? "" })}
          clearable
        />
        <TextInput label="id" inputMode="numeric" value={filters.externalId} error={numberProblem(filters.externalId)} onChange={(e) => update({ externalId: e.currentTarget.value })} />
        <TextInput label="Номер блока" inputMode="numeric" value={filters.chunkId} error={numberProblem(filters.chunkId)} onChange={(e) => update({ chunkId: e.currentTarget.value })} />
      </SimpleGrid>
      <TimeRangeFields from={filters.from} to={filters.to} onFrom={(from) => update({ from })} onTo={(to) => update({ to })} />

      <TotalLine total={data?.total} />
      {error && <Text c="red">Не удалось загрузить события</Text>}
      {isLoading && <Text c="dimmed">Загрузка…</Text>}
      {data && data.items.length === 0 && <Text c="dimmed">Подходящих событий нет.</Text>}

      {data && data.items.length > 0 && (
        <>
          <Table.ScrollContainer minWidth={820} visibleFrom="sm">
            <Table verticalSpacing="xs" highlightOnHover>
              <Table.Thead>
                <Table.Tr>
                  <Table.Th>Время</Table.Th>
                  <Table.Th>Уровень</Table.Th>
                  <Table.Th>Результат</Table.Th>
                  <Table.Th>Операция</Table.Th>
                  <Table.Th>Агент</Table.Th>
                  <Table.Th ta="right">Блок</Table.Th>
                  <Table.Th ta="right">id</Table.Th>
                  <Table.Th>Сообщение</Table.Th>
                </Table.Tr>
              </Table.Thead>
              <Table.Tbody>
                {data.items.map((e) => (
                  <Table.Tr key={e.id} data-event={e.id}>
                    <Table.Td><Time iso={e.ts} /></Table.Td>
                    <Table.Td><LevelBadge level={e.level} /></Table.Td>
                    <Table.Td><ResultBadge result={e.result} /></Table.Td>
                    <Table.Td><Text size="sm">{e.operation}</Text></Table.Td>
                    <Table.Td>{e.worker_id == null ? "—" : (names.get(e.worker_id) ?? `#${e.worker_id}`)}</Table.Td>
                    <Table.Td ta="right">{e.chunk_id ?? "—"}</Table.Td>
                    <Table.Td ta="right">{e.external_id ?? "—"}</Table.Td>
                    <Table.Td>
                      <Text size="sm">{message(e)}</Text>
                      <Details data={e.details} />
                    </Table.Td>
                  </Table.Tr>
                ))}
              </Table.Tbody>
            </Table>
          </Table.ScrollContainer>

          <Stack hiddenFrom="sm" gap="xs">
            {data.items.map((e) => (
              <Card key={e.id} withBorder p="sm" data-event-card={e.id}>
                <Group justify="space-between" wrap="nowrap" mb={4}>
                  <Time iso={e.ts} />
                  <Group gap={4} wrap="nowrap">
                    <LevelBadge level={e.level} />
                    <ResultBadge result={e.result} />
                  </Group>
                </Group>
                <Text size="sm" fw={600}>{e.operation}</Text>
                <Text size="xs" c="dimmed">
                  {e.worker_id == null ? "" : `${names.get(e.worker_id) ?? `#${e.worker_id}`} · `}
                  {e.chunk_id == null ? "" : `блок ${e.chunk_id} · `}
                  {e.external_id == null ? "" : `id ${e.external_id}`}
                </Text>
                <Text size="sm">{message(e)}</Text>
                <Details data={e.details} />
              </Card>
            ))}
          </Stack>

          {pages > 1 && <Pagination total={pages} value={page + 1} onChange={(p) => setPage(p - 1)} />}
        </>
      )}
    </Stack>
  );
}
