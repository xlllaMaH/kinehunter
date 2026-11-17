import { Anchor, Badge, Box, Button, Group, Paper, Progress, SimpleGrid, Stack, Text, Title } from "@mantine/core";
import { Link } from "react-router-dom";

import { formatBytes, formatInt, formatPercent } from "../format";
import { WORKER_STATUS, view } from "../labels";
import type { LiveWork, LiveWorker } from "../stream/types";
import { accentFor } from "../workers/accent";

function WorkSection({ work }: { work: LiveWork }) {
  return (
    <Stack gap={10} data-work-job={work.job_id}>
      <Anchor component={Link} to={`/jobs/${work.job_id}`} fw={500} fz="sm" lineClamp={1} title={work.job_name}>
        {work.job_name}
      </Anchor>

      {work.chunks.map((chunk) => {
        const percent = chunk.ids_total > 0 ? (100 * chunk.ids_done) / chunk.ids_total : 0;
        return (
          <Stack key={chunk.start} gap={4}>
            <Group justify="space-between" wrap="nowrap" gap="xs">
              <Text size="xs" c="dimmed">
                Проверка
              </Text>
              <Text size="xs" fw={600} style={{ whiteSpace: "nowrap", fontVariantNumeric: "tabular-nums" }}>
                {formatInt(chunk.ids_done)} из {formatInt(chunk.ids_total)} · {formatPercent(percent)}
              </Text>
            </Group>
            <Progress value={percent} size="md" radius="xl" aria-label={`Блок ${chunk.start}–${chunk.end}`} />
            <Text size="xs" c="dimmed">
              id {formatInt(chunk.start)} – {formatInt(chunk.end)}
            </Text>
          </Stack>
        );
      })}

      {work.downloads > 0 && (
        <Group justify="space-between" wrap="nowrap" gap="xs">
          <Text size="xs" c="dimmed">
            Скачивание
          </Text>
          <Text size="sm" fw={500}>
            {formatInt(work.downloads)} видео
            {work.bytes_done > 0 && (
              <Text span c="dimmed" fw={400}>
                {" "}
                · {formatBytes(work.bytes_done)}
              </Text>
            )}
          </Text>
        </Group>
      )}
    </Stack>
  );
}

function AgentCard({ worker }: { worker: LiveWorker }) {
  const status = view(WORKER_STATUS, worker.status);
  const accent = accentFor(worker.status);
  return (
    <Paper
      withBorder
      p="md"
      data-worker-work={worker.id}
      style={{ borderLeft: `3px solid ${accent}` }}
    >
      <Stack gap="sm">
        <Group justify="space-between" wrap="nowrap">
          <Group gap={8} wrap="nowrap">
            <Box w={8} h={8} style={{ borderRadius: "50%", background: accent, flexShrink: 0 }} aria-hidden />
            <Text fw={600}>{worker.name}</Text>
          </Group>
          {worker.status !== "online" && (
            <Badge color={status.color} variant="light" size="sm">
              {status.label}
            </Badge>
          )}
        </Group>
        {(worker.work ?? []).map((work, index) => (
          <Box
            key={work.job_id}
            pt={index > 0 ? "sm" : 0}
            style={index > 0 ? { borderTop: "1px solid var(--mantine-color-default-border)" } : undefined}
          >
            <WorkSection work={work} />
          </Box>
        ))}
      </Stack>
    </Paper>
  );
}

/** Работа агентов: кто на каком задании, какой блок проверяет и сколько видео качает. Свободные
 * агенты не показываются: все они на странице «Агенты». */
export function WorkerActivity({ workers, online }: { workers: LiveWorker[]; online: number }) {
  const busy = workers.filter((w) => (w.work?.length ?? 0) > 0);
  return (
    <Stack gap="sm">
      <Group justify="space-between" align="baseline">
        <Title order={3}>Работа агентов</Title>
        <Group gap="md">
          <Text size="sm" c="dimmed" data-testid="workers-online">
            работают {formatInt(busy.length)}, онлайн {formatInt(online)} из {formatInt(workers.length)}
          </Text>
          <Button component={Link} to="/workers" variant="subtle" size="compact-sm">
            Все агенты
          </Button>
        </Group>
      </Group>

      {busy.length === 0 ? (
        <Paper withBorder p="md">
          <Text c="dimmed">Сейчас никто не работает: у агентов нет блоков и загрузок.</Text>
        </Paper>
      ) : (
        <SimpleGrid cols={{ base: 1, sm: 2, lg: 3 }} spacing="md">
          {busy.map((w) => (
            <AgentCard key={w.id} worker={w} />
          ))}
        </SimpleGrid>
      )}
    </Stack>
  );
}
