import {
  Anchor,
  Badge,
  Button,
  Divider,
  Group,
  Modal,
  Stack,
  Text,
  TextInput,
  Tooltip,
} from "@mantine/core";
import { useDisclosure } from "@mantine/hooks";
import { useState } from "react";
import type { ReactNode } from "react";
import { Link } from "react-router-dom";

import { Can } from "../auth/Can";
import {
  formatAgo,
  formatBytes,
  formatDateTime,
  formatInt,
  formatNumber,
} from "../format";
import { WORKER_STATUS, view } from "../labels";
import { positive, toInt } from "../jobs/createBody";
import type { LiveWorker } from "../stream/types";
import { useNow } from "../useNow";
import { useDeleteWorker, usePatchWorker, useRotateToken } from "./queries";

function Row({ label, children }: { label: string; children: ReactNode }) {
  return (
    <Group justify="space-between" wrap="nowrap" gap="md" align="baseline">
      <Text size="sm" c="dimmed">
        {label}
      </Text>
      <Text size="sm" fw={500} ta="right">
        {children}
      </Text>
    </Group>
  );
}

function Section({ title, children }: { title: string; children: ReactNode }) {
  return (
    <Stack gap="xs">
      <Text fw={600}>{title}</Text>
      {children}
    </Stack>
  );
}

function ThreadsForm({ worker }: { worker: LiveWorker }) {
  const patch = usePatchWorker(worker.id);
  const [value, setValue] = useState(String(worker.threads));
  const problem =
    positive("Потоки", value, true) ??
    (value.trim() === "" ? "Введите число" : null);
  const changed = toInt(value) !== worker.threads;
  return (
    <Group align="flex-end" gap="xs" wrap="nowrap">
      <TextInput
        label="Потоки"
        inputMode="numeric"
        w={110}
        value={value}
        error={problem}
        onChange={(e) => setValue(e.currentTarget.value)}
      />
      <Button
        disabled={problem !== null || !changed}
        loading={patch.isPending}
        onClick={() => patch.mutate({ threads: toInt(value) })}
      >
        Применить
      </Button>
    </Group>
  );
}

function Controls({ worker }: { worker: LiveWorker }) {
  const patch = usePatchWorker(worker.id);
  const rotate = useRotateToken(worker.id);
  const remove = useDeleteWorker(worker.id);
  const [confirming, { open, close }] = useDisclosure();
  const [deleting, { open: openDelete, close: closeDelete }] = useDisclosure();
  const disabled = worker.status === "disabled";
  return (
    <Section title="Управление">
      <Stack gap="sm">
        <ThreadsForm key={worker.threads} worker={worker} />
        <Group>
          <Button
            variant={disabled ? "filled" : "light"}
            color={disabled ? undefined : "orange"}
            loading={patch.isPending && patch.variables?.enabled !== undefined}
            onClick={() => patch.mutate({ enabled: disabled })}
          >
            {disabled ? "Включить" : "Отключить"}
          </Button>
          <Can min="admin">
            <Button variant="default" onClick={open}>
              Сменить токен
            </Button>
          </Can>
          <Can min="admin">
            <Tooltip
              label="Работающего агента удалить нельзя: сначала отключите его или остановите службу на сервере"
              disabled={worker.status !== "online"}
              multiline
              w={260}
            >
              <span>
                <Button
                  variant="light"
                  color="red"
                  disabled={worker.status === "online"}
                  onClick={openDelete}
                >
                  Удалить агента
                </Button>
              </span>
            </Tooltip>
          </Can>
        </Group>
      </Stack>
      <Modal
        opened={confirming}
        onClose={close}
        title="Сменить токен агента?"
        centered
      >
        <Text size="sm">
          Агент {worker.name} получит новый токен со следующим heartbeat.
          Прежний токен проработает ещё несколько секунд.
        </Text>
        <Group justify="flex-end" mt="md">
          <Button variant="default" onClick={close}>
            Отмена
          </Button>
          <Button
            loading={rotate.isPending}
            onClick={() => {
              close();
              rotate.mutate();
            }}
          >
            Сменить
          </Button>
        </Group>
      </Modal>
      <Modal
        opened={deleting}
        onClose={closeDelete}
        title="Удалить агента?"
        centered
      >
        <Stack gap="xs">
          <Text size="sm">
            Запись агента {worker.name} будет удалена из системы. Видео,
            результаты и задания останутся.
          </Text>
          <Text size="sm" c="dimmed">
            Если служба агента на его сервере ещё работает, она зарегистрируется
            заново. Чтобы агент не вернулся, остановите её на сервере: sudo
            systemctl disable --now vd-agent.
          </Text>
        </Stack>
        <Group justify="flex-end" mt="md">
          <Button variant="default" onClick={closeDelete}>
            Отмена
          </Button>
          <Button
            color="red"
            loading={remove.isPending}
            onClick={() => remove.mutate(undefined, { onSuccess: closeDelete })}
          >
            Удалить
          </Button>
        </Group>
      </Modal>
    </Section>
  );
}

/** Всё об агенте, что не влезает в короткую карточку: состояние, чем занят, ресурсы и управление. */
export function AgentDetails({
  worker,
  version,
}: {
  worker: LiveWorker;
  version: string | null;
}) {
  const now = useNow();
  const status = view(WORKER_STATUS, worker.status);
  const r = worker.resources;
  const work = worker.work ?? [];
  return (
    <Stack gap="lg">
      <Group gap="xs">
        <Badge color={status.color} variant="light">
          {status.label}
        </Badge>
        {version && (
          <Text size="sm" c="dimmed">
            версия {version}
          </Text>
        )}
      </Group>

      <Section title="Состояние">
        <Row label="Потоков">{formatInt(worker.threads)}</Row>
        <Row label="Блоков в работе">{formatInt(worker.leased_chunks)}</Row>
        <Row label="Загрузок">{formatInt(worker.downloads)}</Row>
        <Row label="Последний heartbeat">
          {formatDateTime(worker.last_heartbeat)} (
          {formatAgo(worker.last_heartbeat, now)})
        </Row>
      </Section>

      <Divider />

      <Section title="Чем занят">
        {work.length === 0 ? (
          <Text size="sm" c="dimmed">
            Сейчас свободен.
          </Text>
        ) : (
          work.map((w) => (
            <Stack key={w.job_id} gap={2}>
              <Anchor
                component={Link}
                to={`/jobs/${w.job_id}`}
                size="sm"
                fw={500}
              >
                {w.job_name}
              </Anchor>
              {w.chunks.map((c) => (
                <Text key={c.start} size="xs" c="dimmed">
                  Блок id {formatInt(c.start)} – {formatInt(c.end)}:{" "}
                  {formatInt(c.ids_done)} из {formatInt(c.ids_total)}
                </Text>
              ))}
              {w.downloads > 0 && (
                <Text size="xs" c="dimmed">
                  Скачивает видео: {formatInt(w.downloads)}
                  {w.bytes_done > 0 && <>, {formatBytes(w.bytes_done)}</>}
                </Text>
              )}
            </Stack>
          ))
        )}
      </Section>

      <Divider />

      <Section title="Ресурсы">
        <Row label="Свободно для видео">
          {formatBytes(r?.disk_free ?? worker.disk_free)}
        </Row>
        <Row label="Нагрузка (1 / 5 / 15 мин)">
          {r?.load_avg
            ? r.load_avg.map((x) => formatNumber(x)).join(" / ")
            : "нет данных"}
        </Row>
        <Row label="Подкачка">
          {r?.swap_used == null
            ? "нет данных"
            : `${formatBytes(r.swap_used)} из ${formatBytes(r.swap_total)}`}
        </Row>
        <Row label="Сеть: отправлено / получено">
          {r?.net_bytes_sent == null
            ? "нет данных"
            : `${formatBytes(r.net_bytes_sent)} / ${formatBytes(r.net_bytes_recv)}`}
        </Row>
        <Text size="xs" c="dimmed">
          Память это память контейнера агента (лимит задаётся в Docker). Диск
          это место, где лежат скачанные видео: когда свободного меньше порога,
          агент не берёт новые блоки.
        </Text>
      </Section>

      <Can min="operator">
        <Divider />
        <Controls worker={worker} />
      </Can>
    </Stack>
  );
}
