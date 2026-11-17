import {
  Anchor,
  Badge,
  Button,
  Card,
  Group,
  MultiSelect,
  Pagination,
  SimpleGrid,
  Stack,
  Table,
  Text,
  TextInput,
  Tooltip,
} from "@mantine/core";
import { useDebouncedValue } from "@mantine/hooks";
import { useState } from "react";

import { Can } from "../auth/Can";
import { formatBytes, formatInt } from "../format";
import { ITEM_STATUS, view } from "../labels";
import { EMPTY_FILTERS, ITEMS_PAGE_SIZE, csvHref, idProblem } from "./filters";
import type { ItemFilters } from "./filters";
import { useItems, useRetryItems } from "./queries";
import type { ItemOut } from "./queries";

const STATUS_OPTIONS = Object.entries(ITEM_STATUS).map(([value, v]) => ({ value, label: v.label }));
// Завершённому заданию повтор недоступен: блоки у него уже никто не возьмёт
const NO_RETRY = new Set(["completed", "failed"]);

function StatusBadge({ status }: { status: string }) {
  const v = view(ITEM_STATUS, status);
  return (
    <Badge color={v.color} variant="light">
      {v.label}
    </Badge>
  );
}

function PageLink({ item }: { item: ItemOut }) {
  if (!item.page_url) return null;
  return (
    <Anchor href={item.page_url} target="_blank" rel="noopener noreferrer" size="xs">
      страница ↗
    </Anchor>
  );
}

const sizeOf = (item: ItemOut) => (item.file_size ?? item.size ?? null);

/** Таблица результатов одного задания: фильтры, постраничный вывод, CSV и повтор ошибочных. */
export function ResultsView({ jobId, jobStatus }: { jobId: number; jobStatus: string }) {
  const [filters, setFilters] = useState<ItemFilters>(EMPTY_FILTERS);
  const [page, setPage] = useState(0);
  // Поиск по названию не шлёт запрос на каждую букву
  const [debouncedTitle] = useDebouncedValue(filters.title, 400);
  const effective: ItemFilters = { ...filters, title: debouncedTitle };
  const { data, isLoading, error } = useItems(jobId, effective, page);
  const retry = useRetryItems(jobId);

  const update = (patch: Partial<ItemFilters>) => {
    setFilters((f) => ({ ...f, ...patch }));
    setPage(0);
  };
  const fromProblem = idProblem(filters.idFrom);
  const toProblem = idProblem(filters.idTo);
  const pages = data ? Math.max(1, Math.ceil(data.total / ITEMS_PAGE_SIZE)) : 1;
  const canRetry = !NO_RETRY.has(jobStatus);

  return (
    <Stack>
      <SimpleGrid cols={{ base: 1, sm: 2, lg: 4 }}>
        <MultiSelect
          label="Статус"
          placeholder="Все"
          data={STATUS_OPTIONS}
          value={filters.statuses}
          onChange={(statuses) => update({ statuses })}
          clearable
        />
        <TextInput
          label="id от"
          inputMode="numeric"
          value={filters.idFrom}
          error={fromProblem}
          onChange={(e) => update({ idFrom: e.currentTarget.value })}
        />
        <TextInput
          label="id до"
          inputMode="numeric"
          value={filters.idTo}
          error={toProblem}
          onChange={(e) => update({ idTo: e.currentTarget.value })}
        />
        <TextInput
          label="Название содержит"
          value={filters.title}
          onChange={(e) => update({ title: e.currentTarget.value })}
        />
      </SimpleGrid>

      <Group justify="space-between">
        <Text size="sm" c="dimmed" data-testid="items-total">
          {data ? `Найдено строк: ${formatInt(data.total)}` : ""}
        </Text>
        <Group gap="xs">
          <Button
            component="a"
            href={csvHref(jobId, effective)}
            download
            variant="default"
            size="xs"
          >
            Скачать CSV
          </Button>
          <Can min="operator">
            <Tooltip
              label="У завершённого задания повтор недоступен"
              disabled={canRetry}
              withArrow
            >
              <Button
                size="xs"
                variant="light"
                disabled={!canRetry}
                loading={retry.isPending}
                onClick={() => retry.mutate()}
              >
                Повторить ошибочные
              </Button>
            </Tooltip>
          </Can>
        </Group>
      </Group>

      {error && <Text c="red">Не удалось загрузить результаты</Text>}
      {isLoading && <Text c="dimmed">Загрузка…</Text>}
      {data && data.items.length === 0 && <Text c="dimmed">Подходящих строк нет.</Text>}

      {data && data.items.length > 0 && (
        <>
          <Table.ScrollContainer minWidth={760} visibleFrom="sm">
            <Table verticalSpacing="xs" highlightOnHover>
              <Table.Thead>
                <Table.Tr>
                  <Table.Th>id</Table.Th>
                  <Table.Th>Статус</Table.Th>
                  <Table.Th>Название</Table.Th>
                  <Table.Th ta="right">HTTP</Table.Th>
                  <Table.Th ta="right">Попыток</Table.Th>
                  <Table.Th ta="right">Размер</Table.Th>
                  <Table.Th>Ошибка</Table.Th>
                </Table.Tr>
              </Table.Thead>
              <Table.Tbody>
                {data.items.map((item) => (
                  <Table.Tr key={item.external_id} data-item={item.external_id}>
                    <Table.Td>{item.external_id}</Table.Td>
                    <Table.Td>
                      <StatusBadge status={item.status} />
                    </Table.Td>
                    <Table.Td>
                      <Stack gap={0}>
                        <Text size="sm">{item.title ?? "—"}</Text>
                        <PageLink item={item} />
                      </Stack>
                    </Table.Td>
                    <Table.Td ta="right">{item.http_status ?? "—"}</Table.Td>
                    <Table.Td ta="right">{formatInt(item.attempts)}</Table.Td>
                    <Table.Td ta="right">{formatBytes(sizeOf(item))}</Table.Td>
                    <Table.Td>
                      <Text size="xs" c="red">
                        {item.error ?? ""}
                      </Text>
                    </Table.Td>
                  </Table.Tr>
                ))}
              </Table.Tbody>
            </Table>
          </Table.ScrollContainer>

          <Stack hiddenFrom="sm" gap="xs">
            {data.items.map((item) => (
              <Card key={item.external_id} withBorder p="sm" data-item-card={item.external_id}>
                <Group justify="space-between" wrap="nowrap">
                  <Text fw={600}>id {item.external_id}</Text>
                  <StatusBadge status={item.status} />
                </Group>
                <Text size="sm">{item.title ?? "—"}</Text>
                <Text size="xs" c="dimmed">
                  HTTP {item.http_status ?? "—"} · попыток {formatInt(item.attempts)} ·{" "}
                  {formatBytes(sizeOf(item))}
                </Text>
                {item.error && (
                  <Text size="xs" c="red">
                    {item.error}
                  </Text>
                )}
                <PageLink item={item} />
              </Card>
            ))}
          </Stack>

          {pages > 1 && (
            <Pagination total={pages} value={page + 1} onChange={(p) => setPage(p - 1)} />
          )}
        </>
      )}
    </Stack>
  );
}
