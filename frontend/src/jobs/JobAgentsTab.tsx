import { Badge, Button, Group, Paper, Stack, Text, TextInput } from "@mantine/core";
import { useState } from "react";

import { Can } from "../auth/Can";
import { WORKER_STATUS, view } from "../labels";
import { useWorkers } from "../workers/queries";
import { positive, toInt } from "./createBody";
import { useJobWorkers } from "./queries";
import type { JobDetail } from "./queries";

type WorkerRow = NonNullable<ReturnType<typeof useWorkers>["data"]>[number];

// Карточки вместо таблицы: так же удобно на телефоне, где таблица не помещается
function AgentRow({ job, worker }: { job: JobDetail; worker: WorkerRow }) {
  const { assign, unassign } = useJobWorkers(job.id);
  const link = job.workers.find((w) => w.worker_id === worker.id);
  const [threads, setThreads] = useState(link?.threads == null ? "" : String(link.threads));
  const status = view(WORKER_STATUS, worker.status);
  const problem = positive("Потоки", threads, true);
  const busy = assign.isPending || unassign.isPending;

  return (
    <Paper withBorder p="sm" data-worker-row={worker.id}>
      <Stack gap="xs">
        <Group justify="space-between" wrap="nowrap">
          <Group gap="xs">
            <Text fw={600}>{worker.name}</Text>
            <Badge color={status.color} variant="light">
              {status.label}
            </Badge>
          </Group>
          {link ? (
            <Badge variant="light">подключён</Badge>
          ) : (
            <Text size="sm" c="dimmed">
              не подключён
            </Text>
          )}
        </Group>
        <Can min="operator">
          <Group align="flex-start" gap="xs">
            <TextInput
              aria-label={`Потоки ${worker.name} в этом задании`}
              placeholder={`потоки (как у агента: ${worker.threads})`}
              inputMode="numeric"
              size="xs"
              w={{ base: "100%", xs: 200 }}
              value={threads}
              error={problem}
              onChange={(e) => setThreads(e.currentTarget.value)}
            />
            <Button
              size="xs"
              variant={link ? "default" : "filled"}
              disabled={busy || problem !== null}
              onClick={() => assign.mutate({ workerId: worker.id, threads: toInt(threads) ?? null })}
            >
              {link ? "Сохранить потоки" : "Подключить"}
            </Button>
            {link && (
              <Button
                size="xs"
                color="red"
                variant="light"
                disabled={busy}
                onClick={() => unassign.mutate(worker.id)}
              >
                Снять
              </Button>
            )}
          </Group>
        </Can>
      </Stack>
    </Paper>
  );
}

/** Какие агенты работают над заданием. Пока никто не подключён, блоки берут все агенты. */
export function JobAgentsTab({ job }: { job: JobDetail }) {
  const workers = useWorkers({ refetchMs: 5000 });
  return (
    <Stack>
      <Text size="sm" c="dimmed">
        {job.workers.length === 0
          ? "Задание открыто для всех агентов. Подключите агента, и блоки будут получать только подключённые."
          : "Блоки получают только подключённые агенты. Последнего агента снять нельзя."}
      </Text>
      {workers.isLoading && <Text c="dimmed">Загрузка…</Text>}
      {workers.data?.map((w) => (
        // key включает потоки в задании: после сохранения поле обновится из ответа сервера
        <AgentRow
          key={`${w.id}-${job.workers.find((x) => x.worker_id === w.id)?.threads ?? "-"}`}
          job={job}
          worker={w}
        />
      ))}
    </Stack>
  );
}
