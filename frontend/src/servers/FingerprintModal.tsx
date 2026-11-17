import { Alert, Button, Code, Group, Modal, Stack, Text } from "@mantine/core";

import { useTrustHostKey } from "./queries";
import type { ServerOut } from "./queries";

/** Подтверждение отпечатка SSH-хоста: человек сверяет его с настоящим и подтверждает. */
export function FingerprintModal({ server, onClose }: { server: ServerOut | null; onClose: () => void }) {
  const trust = useTrustHostKey();
  if (!server || !server.pending_fingerprint) return null;
  const fingerprint = server.pending_fingerprint;
  const changed = server.host_key_confirmed;

  return (
    <Modal opened onClose={onClose} title={`Отпечаток сервера ${server.name}`} size="lg">
      <Stack>
        {changed && (
          <Alert color="red" title="Отпечаток изменился">
            Раньше вы подтвердили другой ключ: <Code>{server.host_key_fingerprint}</Code>. Если сервер не
            переустанавливали, это может быть чужая машина по тому же адресу. Подтверждайте только если ждали замену.
          </Alert>
        )}
        <Text size="sm">
          Сервер {server.host}:{server.port} показал такой отпечаток ключа:
        </Text>
        <Code block fz="md" data-testid="pending-fingerprint">
          {fingerprint}
        </Code>
        <Text size="sm" c="dimmed">
          Сравните его с настоящим: на самом сервере выполните{" "}
          <Code>ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub</Code>. Подтверждённый отпечаток запоминается, и дальше
          координатор подключается только к серверу с этим ключом.
        </Text>
        <Group justify="flex-end">
          <Button variant="default" onClick={onClose}>
            Отмена
          </Button>
          <Button
            color={changed ? "red" : undefined}
            loading={trust.isPending}
            onClick={() => trust.mutate({ id: server.id, fingerprint }, { onSuccess: onClose })}
          >
            {changed ? "Принять новый отпечаток" : "Отпечаток верный"}
          </Button>
        </Group>
      </Stack>
    </Modal>
  );
}
