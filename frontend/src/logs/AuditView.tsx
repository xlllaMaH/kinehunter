import { Card, Group, MultiSelect, Pagination, SimpleGrid, Stack, Table, Text, TextInput } from "@mantine/core";
import { useDebouncedValue } from "@mantine/hooks";
import { useState } from "react";

import { useAuth } from "../auth/AuthContext";
import { Details, RESULT_OPTIONS, ResultBadge, Time, TimeRangeFields, TotalLine } from "./common";
import { useAudit } from "./queries";
import { EMPTY_AUDIT_FILTERS, LOG_PAGE_SIZE } from "./queryBuild";
import type { AuditFilters } from "./queryBuild";
import type { AuditOut } from "./queries";

const target = (a: AuditOut) => [a.target_type, a.target_id].filter(Boolean).join(" ");

/** Журнал действий пользователей (только администратор). */
export function AuditView() {
  const { can } = useAuth();
  const [filters, setFilters] = useState<AuditFilters>(EMPTY_AUDIT_FILTERS);
  const [page, setPage] = useState(0);
  const [debounced] = useDebouncedValue(filters, 400);
  // Роль проверяет сервер (403); здесь просто не шлём запрос, если кнопки всё равно скрыты
  const { data, isLoading, error } = useAudit(debounced, page, can("admin"));
  const update = (patch: Partial<AuditFilters>) => {
    setFilters((f) => ({ ...f, ...patch }));
    setPage(0);
  };
  const pages = data ? Math.max(1, Math.ceil(data.total / LOG_PAGE_SIZE)) : 1;

  return (
    <Stack>
      <SimpleGrid cols={{ base: 1, sm: 2, lg: 3 }}>
        <TextInput label="Пользователь" placeholder="логин" value={filters.username} onChange={(e) => update({ username: e.currentTarget.value })} />
        <TextInput label="Действие" placeholder="например job.stop" value={filters.action} onChange={(e) => update({ action: e.currentTarget.value })} />
        <MultiSelect label="Результат" placeholder="Все" data={RESULT_OPTIONS} value={filters.results} onChange={(results) => update({ results })} clearable />
      </SimpleGrid>
      <TimeRangeFields from={filters.from} to={filters.to} onFrom={(from) => update({ from })} onTo={(to) => update({ to })} />

      <TotalLine total={data?.total} />
      {error && <Text c="red">Не удалось загрузить журнал аудита</Text>}
      {isLoading && <Text c="dimmed">Загрузка…</Text>}
      {data && data.items.length === 0 && <Text c="dimmed">Подходящих записей нет.</Text>}

      {data && data.items.length > 0 && (
        <>
          <Table.ScrollContainer minWidth={760} visibleFrom="sm">
            <Table verticalSpacing="xs" highlightOnHover>
              <Table.Thead>
                <Table.Tr>
                  <Table.Th>Время</Table.Th>
                  <Table.Th>Пользователь</Table.Th>
                  <Table.Th>Действие</Table.Th>
                  <Table.Th>Объект</Table.Th>
                  <Table.Th>Результат</Table.Th>
                  <Table.Th>Адрес</Table.Th>
                </Table.Tr>
              </Table.Thead>
              <Table.Tbody>
                {data.items.map((a) => (
                  <Table.Tr key={a.id} data-audit={a.id}>
                    <Table.Td><Time iso={a.ts} /></Table.Td>
                    <Table.Td>{a.username ?? "—"}</Table.Td>
                    <Table.Td>
                      <Text size="sm">{a.action}</Text>
                      <Details data={a.details} />
                    </Table.Td>
                    <Table.Td>{target(a) || "—"}</Table.Td>
                    <Table.Td><ResultBadge result={a.result} /></Table.Td>
                    <Table.Td>{a.ip ?? "—"}</Table.Td>
                  </Table.Tr>
                ))}
              </Table.Tbody>
            </Table>
          </Table.ScrollContainer>

          <Stack hiddenFrom="sm" gap="xs">
            {data.items.map((a) => (
              <Card key={a.id} withBorder p="sm" data-audit-card={a.id}>
                <Group justify="space-between" wrap="nowrap" mb={4}>
                  <Time iso={a.ts} />
                  <ResultBadge result={a.result} />
                </Group>
                <Text size="sm" fw={600}>{a.action}</Text>
                <Text size="xs" c="dimmed">
                  {a.username ?? "—"} · {a.ip ?? "—"}
                  {target(a) ? ` · ${target(a)}` : ""}
                </Text>
                <Details data={a.details} />
              </Card>
            ))}
          </Stack>

          {pages > 1 && <Pagination total={pages} value={page + 1} onChange={(p) => setPage(p - 1)} />}
        </>
      )}
    </Stack>
  );
}
