import { Alert, Badge, Button, Code, Group, List, Stack, Text, TextInput } from "@mantine/core";
import { useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";

import { formatAgo } from "../format";
import { SERVER_STATUS, view } from "../labels";
import { useNow } from "../useNow";
import { useDeleteServer, usePatchServer } from "./queries";
import type { ServerOut } from "./queries";

function Row({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <Group justify="space-between" wrap="nowrap" align="flex-start">
      <Text size="sm" c="dimmed">
        {label}
      </Text>
      <Text size="sm" ta="right" style={{ minWidth: 0, wordBreak: "break-word" }}>
        {children}
      </Text>
    </Group>
  );
}

function CheckInfo({ info }: { info: NonNullable<ServerOut["check_info"]> }) {
  const problems = (info.problems as string[] | undefined) ?? [];
  const warnings = (info.warnings as string[] | undefined) ?? [];
  const value = (key: string) => (info[key] == null ? "нет" : String(info[key]));
  return (
    <Stack gap={4} data-testid="check-info">
      <Row label="Система">{value("os")}</Row>
      <Row label="Python">{value("python")}</Row>
      <Row label="systemd">{value("systemd")}</Row>
      <Row label="ffmpeg">{info.ffmpeg ? "есть" : "нет"}</Row>
      <Row label="Свободно в /var/lib">
        {info.disk_free_mb == null ? "неизвестно" : `${String(info.disk_free_mb)} МБ`}
      </Row>
      {problems.length > 0 && (
        <Alert color="red" title="Мешает установке">
          <List size="sm">
            {problems.map((p) => (
              <List.Item key={p}>{p}</List.Item>
            ))}
          </List>
        </Alert>
      )}
      {warnings.length > 0 && (
        <Alert color="yellow" title="Стоит знать">
          <List size="sm">
            {warnings.map((w) => (
              <List.Item key={w}>{w}</List.Item>
            ))}
          </List>
        </Alert>
      )}
    </Stack>
  );
}

/** Журнал установки: моноширинный, листается вниз сам, пока человек не прокрутил вверх. */
function DeployLog({ lines }: { lines: string[] }) {
  const ref = useRef<HTMLPreElement>(null);
  useEffect(() => {
    const el = ref.current;
    if (el) el.scrollTop = el.scrollHeight;
  }, [lines.length]);
  return (
    <Code block ref={ref} mah={220} style={{ overflow: "auto" }} data-testid="deploy-log">
      {lines.join("\n")}
    </Code>
  );
}

interface Props {
  server: ServerOut;
  onCheck: () => void;
  onFingerprint: () => void;
  onDeploy: () => void;
  onClosed: () => void;
}

/** Панель «Подробнее»: состояние, итог проверки, журнал установки и управление. */
export function ServerDetails({ server, onCheck, onFingerprint, onDeploy, onClosed }: Props) {
  const now = useNow();
  const status = view(SERVER_STATUS, server.status);
  const patch = usePatchServer();
  const del = useDeleteServer();
  const [threads, setThreads] = useState(String(server.threads));
  const [confirmDelete, setConfirmDelete] = useState(false);
  const deploying = server.status === "deploying";
  const outdated = server.latest_version !== null && server.agent_version !== server.latest_version;

  return (
    <Stack>
      <Group gap="xs">
        <Badge color={status.color} variant="light">
          {status.label}
        </Badge>
        {server.agent_version && <Badge variant="outline">агент {server.agent_version}</Badge>}
        {server.status === "deployed" && outdated && (
          <Badge color="yellow" variant="light">
            есть {server.latest_version}
          </Badge>
        )}
      </Group>

      {server.last_error && (
        <Alert color="red" role="alert">
          {server.last_error}
        </Alert>
      )}

      <Stack gap={4}>
        <Row label="Адрес">
          {server.host}:{server.port}
        </Row>
        <Row label="Пользователь">{server.ssh_user}</Row>
        <Row label="Вход">{server.auth_type === "key" ? "SSH-ключ" : "пароль"} (хранится зашифрованным)</Row>
        <Row label="Отпечаток хоста">
          {server.host_key_fingerprint ? <Code>{server.host_key_fingerprint}</Code> : "не подтверждён"}
        </Row>
        <Row label="Проверен">{server.checked_at ? formatAgo(server.checked_at, now) : "ещё нет"}</Row>
        <Row label="Установлен">{server.deployed_at ? formatAgo(server.deployed_at, now) : "ещё нет"}</Row>
      </Stack>

      <Group>
        {server.pending_fingerprint ? (
          <Button size="compact-md" onClick={onFingerprint}>
            Подтвердить отпечаток
          </Button>
        ) : (
          <Button size="compact-md" variant="default" onClick={onCheck} disabled={deploying}>
            Проверить
          </Button>
        )}
        {server.host_key_confirmed && !server.pending_fingerprint && (
          <Button component={Link} to={`/terminal?server=${server.id}`} size="compact-md" variant="default">
            Терминал
          </Button>
        )}
        {server.host_key_confirmed && !server.pending_fingerprint && (
          <Button size="compact-md" onClick={onDeploy} disabled={deploying}>
            {server.status === "deployed" ? "Обновить агента" : "Развернуть агента"}
          </Button>
        )}
      </Group>

      {server.check_info && (
        <>
          <Text fw={600}>Итог проверки</Text>
          <CheckInfo info={server.check_info} />
        </>
      )}

      {server.deploy_log.length > 0 && (
        <>
          <Text fw={600}>Ход установки</Text>
          <DeployLog lines={server.deploy_log} />
        </>
      )}

      <Text fw={600}>Настройки</Text>
      <Group align="flex-end" wrap="nowrap">
        <TextInput
          label="Потоки агента"
          value={threads}
          onChange={(e) => setThreads(e.currentTarget.value)}
          inputMode="numeric"
        />
        <Button
          variant="default"
          loading={patch.isPending}
          disabled={!/^\d+$/.test(threads) || Number(threads) < 1 || Number(threads) === server.threads}
          onClick={() => patch.mutate({ id: server.id, body: { threads: Number(threads) } })}
        >
          Сохранить
        </Button>
      </Group>
      <Text size="xs" c="dimmed">
        Новое число потоков применится при следующей установке или обновлении агента. Сменить число потоков работающему
        агенту можно на странице «Агенты».
      </Text>

      <Group justify="flex-end" mt="md">
        {confirmDelete ? (
          <>
            <Text size="sm">Забыть сервер и его доступ? Установленный агент останется работать.</Text>
            <Button variant="default" size="compact-sm" onClick={() => setConfirmDelete(false)}>
              Отмена
            </Button>
            <Button
              color="red"
              size="compact-sm"
              loading={del.isPending}
              onClick={() => del.mutate(server.id, { onSuccess: onClosed })}
            >
              Удалить
            </Button>
          </>
        ) : (
          <Button
            color="red"
            variant="subtle"
            size="compact-sm"
            onClick={() => setConfirmDelete(true)}
            disabled={deploying}
          >
            Удалить сервер
          </Button>
        )}
      </Group>
    </Stack>
  );
}
