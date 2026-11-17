import { Group, Progress, Text } from "@mantine/core";

/** Доля занятого в процентах; без данных или без общего объёма null. */
export const ratio = (used?: number | null, total?: number | null): number | null =>
  used == null || !total ? null : Math.min(100, (100 * used) / total);

// Подсветка только для глаза: жёлтая от 75%, красная от 90% (решений на ней не строится)
const colorFor = (percent: number | null): string =>
  percent !== null && percent >= 90 ? "red" : percent !== null && percent >= 75 ? "yellow" : "blue";

export function Gauge({ label, percent, text }: { label: string; percent: number | null; text: string }) {
  return (
    <div>
      <Group justify="space-between" mb={3} wrap="nowrap" gap="xs">
        <Text size="sm" fw={500}>
          {label}
        </Text>
        <Text size="xs" c="dimmed" ta="right">
          {text}
        </Text>
      </Group>
      <Progress value={percent ?? 0} size="md" radius="xl" color={colorFor(percent)} aria-label={label} />
    </div>
  );
}
