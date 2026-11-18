import { Alert, Button, Group, Select, Stack, Text, Title } from "@mantine/core";
import { useState } from "react";
import { useSearchParams } from "react-router-dom";

import { errorMessage } from "../api/notify";
import { useAuth } from "../auth/AuthContext";
import { useServers } from "../servers/queries";
import { TerminalView } from "../terminal/TerminalView";
import type { TerminalState } from "../terminal/TerminalView";

/** Терминал на сервере по SSH (только admin). Выбор сервера, подключение, окно xterm.js. */
export function TerminalPage() {
  const { can } = useAuth();
  const servers = useServers({ enabled: can("admin") });
  const [params, setParams] = useSearchParams();
  const [state, setState] = useState<TerminalState>("closed");
  const [message, setMessage] = useState<string | null>(null);
  // `session` растёт при каждом «Подключить»; 0 значит, что терминал ещё не открывали
  const [session, setSession] = useState(0);

  if (!can("admin")) return <Text>Эта страница доступна только администратору.</Text>;

  const usable = (servers.data ?? []).filter((s) => s.host_key_confirmed);
  const selected = Number(params.get("server")) || null;
  const chosen = usable.find((s) => s.id === selected) ?? null;
  const connect = () => setSession((n) => n + 1);

  return (
    <Stack>
      <Title order={2}>Терминал</Title>
      <Text size="sm" c="dimmed">
        Оболочка на сервере по SSH. Ключи остаются на координаторе, в браузер приходит только поток. Все команды пишутся
        в журнал аудита, опасные (удаление системных папок, перезагрузка, форматирование дисков) не выполняются, а
        сессия закрывается после 10 минут без ввода.
      </Text>
      {servers.isError && <Alert color="red">{errorMessage(servers.error)}</Alert>}
      <Group align="flex-end">
        <Select
          label="Сервер"
          placeholder={servers.isLoading ? "Загрузка…" : "Выберите сервер"}
          data={usable.map((s) => ({ value: String(s.id), label: `${s.name} (${s.ssh_user}@${s.host})` }))}
          value={chosen ? String(chosen.id) : null}
          onChange={(value) => {
            setParams(value ? { server: value } : {});
            setSession(0);
            setState("closed");
            setMessage(null);
          }}
          style={{ minWidth: 280 }}
          nothingFoundMessage="Нет серверов с подтверждённым отпечатком"
        />
        <Button onClick={connect} disabled={!chosen || state === "connecting" || state === "open"}>
          {session === 0 ? "Подключить" : "Подключить заново"}
        </Button>
        {state === "open" && (
          <Button variant="default" onClick={() => setSession(0)}>
            Отключить
          </Button>
        )}
      </Group>
      {message && state === "closed" && <Alert color="yellow">{message}</Alert>}
      {chosen && session > 0 && (
        <TerminalView
          serverId={chosen.id}
          session={session}
          onState={(next, text) => {
            setState(next);
            setMessage(text ?? null);
          }}
        />
      )}
    </Stack>
  );
}
