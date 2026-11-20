import { Box, Progress, Stack, Text, Tooltip } from "@mantine/core";

import { formatBytes } from "../format";
import { useStorage } from "../media/queries";

/** Цвет полоски по заполнению: зелёный, затем жёлтый с 70%, красный с 90%. */
export function storageColor(percent: number): string {
  if (percent >= 90) return "red";
  if (percent >= 70) return "yellow";
  return "green";
}

/** Занятое место в хранилище видео (S3) внизу боковой панели. Пока данные не пришли или запрос
 * не удался, не показывается: пустая полоска врала бы про «0 ГБ». */
export function StorageMeter({ rail }: { rail: boolean }) {
  const { data } = useStorage();
  if (!data || typeof data.used_bytes !== "number") return null;

  const used = data.used_bytes;
  const total = data.total_bytes ?? null;
  const percent = total ? Math.min(100, (used / total) * 100) : null;
  const text = total
    ? `${formatBytes(used)} из ${formatBytes(total)}`
    : formatBytes(used);
  const summary = `Хранилище видео: ${text}`;

  const bar = (
    <Progress
      value={percent ?? 0}
      color={percent === null ? "gray" : storageColor(percent)}
      size={rail ? "sm" : "md"}
      radius="xl"
      aria-label={summary}
      aria-valuetext={text}
    />
  );

  if (rail) {
    return (
      <Tooltip label={summary} position="right" withArrow>
        <Box px={6} data-testid="storage-meter">
          {bar}
        </Box>
      </Tooltip>
    );
  }
  return (
    <Stack gap={4} px="sm" data-testid="storage-meter">
      <Text size="xs" c="dimmed">
        Хранилище видео
      </Text>
      {percent !== null && bar}
      <Text size="xs">
        {text}
        {percent !== null && (
          <Text span size="xs" c="dimmed">
            {" "}
            ({Math.round(percent)}%)
          </Text>
        )}
      </Text>
    </Stack>
  );
}
