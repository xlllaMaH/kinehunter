import { Alert, Button, Drawer, Group, SimpleGrid, Stack, Text, Title } from "@mantine/core";
import { useState } from "react";

import { useAuth } from "../auth/AuthContext";
import { errorMessage } from "../api/notify";
import { AddServerModal } from "../servers/AddServerModal";
import { FingerprintModal } from "../servers/FingerprintModal";
import { ServerCard } from "../servers/ServerCard";
import { ServerDetails } from "../servers/ServerDetails";
import { useCheckServer, useDeployServer, useServers } from "../servers/queries";

/** Серверы, на которые координатор по SSH ставит агентов. Страница только для admin. */
export function ServersPage() {
  const { can } = useAuth();
  const servers = useServers({ enabled: can("admin") });
  const check = useCheckServer();
  const deploy = useDeployServer();
  const [adding, setAdding] = useState(false);
  // Открытые окна хранят только id: данные берутся из свежего списка и обновляются на глазах
  const [detailsId, setDetailsId] = useState<number | null>(null);
  const [fingerprintId, setFingerprintId] = useState<number | null>(null);

  const list = servers.data ?? [];
  const details = list.find((s) => s.id === detailsId) ?? null;
  const fingerprint = list.find((s) => s.id === fingerprintId) ?? null;
  const checkingId = check.isPending ? check.variables : null;
  const deployingId = deploy.isPending ? deploy.variables : null;

  // После проверки сервер мог показать отпечаток: сразу открываем окно подтверждения
  const runCheck = (id: number) =>
    check.mutate(id, { onSuccess: (s) => s.pending_fingerprint && setFingerprintId(id) });

  if (!can("admin")) return <Text>Эта страница доступна только администратору.</Text>;

  return (
    <Stack>
      <Group justify="space-between">
        <Title order={2}>Серверы</Title>
        <Button onClick={() => setAdding(true)}>Добавить сервер</Button>
      </Group>
      <Text size="sm" c="dimmed">
        Сюда добавляются машины, на которые координатор по SSH ставит агента. Порядок: добавить, проверить, подтвердить
        отпечаток, развернуть.
      </Text>

      {servers.isError && (
        <Alert color="red" role="alert">
          {errorMessage(servers.error)}
        </Alert>
      )}
      {servers.isLoading && <Text c="dimmed">Загрузка…</Text>}
      {servers.isSuccess && list.length === 0 && <Text c="dimmed">Серверов пока нет.</Text>}
      <SimpleGrid cols={{ base: 1, md: 2, xl: 3 }}>
        {list.map((s) => (
          <ServerCard
            key={s.id}
            server={s}
            busy={checkingId === s.id || deployingId === s.id}
            onDetails={() => setDetailsId(s.id)}
            onCheck={() => runCheck(s.id)}
            onFingerprint={() => setFingerprintId(s.id)}
            onDeploy={() => deploy.mutate(s.id)}
          />
        ))}
      </SimpleGrid>

      <AddServerModal opened={adding} onClose={() => setAdding(false)} onCreated={(id) => runCheck(id)} />
      <FingerprintModal server={fingerprint} onClose={() => setFingerprintId(null)} />
      <Drawer
        opened={details !== null}
        onClose={() => setDetailsId(null)}
        position="right"
        size="min(100vw, 520px)"
        title={
          details ? (
            <Text fw={700} fz="lg">
              {details.name}
            </Text>
          ) : null
        }
      >
        {details && (
          <ServerDetails
            server={details}
            onCheck={() => runCheck(details.id)}
            onFingerprint={() => setFingerprintId(details.id)}
            onDeploy={() => deploy.mutate(details.id)}
            onClosed={() => setDetailsId(null)}
          />
        )}
      </Drawer>
    </Stack>
  );
}
