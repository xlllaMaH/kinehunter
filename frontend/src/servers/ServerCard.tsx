import { Badge, Box, Button, Group, Loader, Paper, Stack, Text } from "@mantine/core";

import { SERVER_STATUS, view } from "../labels";
import type { ServerOut } from "./queries";

const ACCENT: Record<string, string> = {
  new: "var(--mantine-color-gray-5)",
  checked: "var(--mantine-color-cyan-6)",
  deploying: "var(--mantine-color-blue-6)",
  deployed: "var(--mantine-color-green-6)",
  failed: "var(--mantine-color-red-6)",
};

/** Что человеку делать дальше с этим сервером (одна подсказка вместо россыпи кнопок). */
export function nextStep(server: ServerOut): string {
  if (server.status === "deploying") return "Идёт установка агента…";
  if (server.pending_fingerprint) return "Подтвердите отпечаток сервера";
  if (!server.host_key_confirmed) return "Нажмите «Проверить»: сервер покажет отпечаток";
  if (server.status === "deployed") {
    return server.latest_version && server.agent_version !== server.latest_version
      ? `Есть новая версия агента ${server.latest_version}`
      : "Агент работает";
  }
  if (server.status === "checked") return "Сервер подходит: можно ставить агента";
  if (server.status === "failed") return server.last_error ?? "Ошибка";
  return "Проверьте сервер перед установкой";
}

interface Props {
  server: ServerOut;
  busy: boolean;
  onDetails: () => void;
  onCheck: () => void;
  onFingerprint: () => void;
  onDeploy: () => void;
}

/** Короткая карточка сервера: имя, адрес, статус и одна главная кнопка. Остальное в «Подробнее». */
export function ServerCard({ server, busy, onDetails, onCheck, onFingerprint, onDeploy }: Props) {
  const status = view(SERVER_STATUS, server.status);
  const deploying = server.status === "deploying";
  const outdated =
    server.status === "deployed" && server.latest_version !== null && server.agent_version !== server.latest_version;

  let primary;
  if (server.pending_fingerprint) {
    primary = (
      <Button size="compact-sm" onClick={onFingerprint} aria-label={`Подтвердить отпечаток: ${server.name}`}>
        Подтвердить отпечаток
      </Button>
    );
  } else if (!server.host_key_confirmed || server.status === "new" || server.status === "failed") {
    primary = (
      <Button size="compact-sm" onClick={onCheck} loading={busy} aria-label={`Проверить: ${server.name}`}>
        Проверить
      </Button>
    );
  } else if (server.status === "checked" || outdated) {
    primary = (
      <Button size="compact-sm" onClick={onDeploy} loading={busy} aria-label={`Развернуть: ${server.name}`}>
        {outdated ? "Обновить агента" : "Развернуть агента"}
      </Button>
    );
  }

  return (
    <Paper
      withBorder
      p="md"
      data-server={server.id}
      style={{ borderLeft: `3px solid ${ACCENT[server.status] ?? ACCENT.new}` }}
    >
      <Stack gap="sm">
        <Group justify="space-between" wrap="nowrap">
          <Group gap={8} wrap="nowrap" style={{ minWidth: 0 }}>
            <Box
              w={9}
              h={9}
              style={{ borderRadius: "50%", background: ACCENT[server.status], flexShrink: 0 }}
              aria-hidden
            />
            <Text fw={600} fz="lg" lineClamp={1} component="h3">
              {server.name}
            </Text>
            <Badge color={status.color} variant="light" size="sm">
              {status.label}
            </Badge>
          </Group>
          <Button variant="default" size="compact-sm" onClick={onDetails} aria-label={`Подробнее: ${server.name}`}>
            Подробнее
          </Button>
        </Group>

        <Text size="sm" c="dimmed">
          {server.ssh_user}@{server.host}:{server.port}
        </Text>
        <Group gap="xs" wrap="nowrap" align="flex-start">
          {deploying && <Loader size="xs" mt={3} />}
          <Text size="sm" c={server.status === "failed" ? "red" : undefined} data-testid="next-step" lineClamp={3}>
            {nextStep(server)}
          </Text>
        </Group>
        {server.agent_version && (
          <Text size="xs" c="dimmed">
            Агент {server.agent_version}
          </Text>
        )}
        {primary && <Group>{primary}</Group>}
      </Stack>
    </Paper>
  );
}
