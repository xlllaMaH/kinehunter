import { Badge, Code, Collapse, Group, SimpleGrid, Text, TextInput, UnstyledButton } from "@mantine/core";
import { useState } from "react";

import { formatDateTime } from "../format";
import type { StatusView } from "../labels";
import { view } from "../labels";

export const LEVELS: Record<string, StatusView> = {
  debug: { label: "отладка", color: "gray" },
  info: { label: "инфо", color: "blue" },
  warning: { label: "предупреждение", color: "yellow" },
  error: { label: "ошибка", color: "red" },
};

export const RESULTS: Record<string, StatusView> = {
  success: { label: "успех", color: "green" },
  failure: { label: "сбой", color: "red" },
  denied: { label: "отказ", color: "orange" },
};

export const LEVEL_OPTIONS = Object.entries(LEVELS).map(([value, v]) => ({ value, label: v.label }));
export const RESULT_OPTIONS = Object.entries(RESULTS).map(([value, v]) => ({ value, label: v.label }));

export function LevelBadge({ level }: { level: string }) {
  const v = view(LEVELS, level);
  return (
    <Badge color={v.color} variant="light">
      {v.label}
    </Badge>
  );
}

export function ResultBadge({ result }: { result: string }) {
  const v = view(RESULTS, result);
  return (
    <Badge color={v.color} variant="light">
      {v.label}
    </Badge>
  );
}

export function Time({ iso }: { iso: string }) {
  return (
    <Text size="sm" style={{ whiteSpace: "nowrap" }}>
      {formatDateTime(iso)}
    </Text>
  );
}

/** Подробности записи (JSON). Свёрнуты, пока не нажмёшь «детали»; пустых деталей нет вовсе. */
export function Details({ data }: { data: Record<string, unknown> | null | undefined }) {
  const [open, setOpen] = useState(false);
  if (!data || Object.keys(data).length === 0) return null;
  return (
    <div>
      <UnstyledButton onClick={() => setOpen((o) => !o)} aria-expanded={open}>
        <Text size="xs" c="blue">
          {open ? "скрыть детали" : "детали"}
        </Text>
      </UnstyledButton>
      <Collapse expanded={open} keepMounted={false}>
        <Code block mt={4}>
          {JSON.stringify(data, null, 2)}
        </Code>
      </Collapse>
    </div>
  );
}

/** Поля «с» и «по» (местное время). */
export function TimeRangeFields({
  from,
  to,
  onFrom,
  onTo,
}: {
  from: string;
  to: string;
  onFrom: (v: string) => void;
  onTo: (v: string) => void;
}) {
  return (
    <SimpleGrid cols={{ base: 1, sm: 2 }}>
      <TextInput label="С" type="datetime-local" value={from} onChange={(e) => onFrom(e.currentTarget.value)} />
      <TextInput label="По" type="datetime-local" value={to} onChange={(e) => onTo(e.currentTarget.value)} />
    </SimpleGrid>
  );
}

export function TotalLine({ total }: { total: number | undefined }) {
  return (
    <Group>
      <Text size="sm" c="dimmed" data-testid="log-total">
        {total === undefined ? "" : `Записей: ${total}`}
      </Text>
    </Group>
  );
}
