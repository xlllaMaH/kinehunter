import { Alert, Drawer, SimpleGrid, Stack, Text, Title } from "@mantine/core";
import { useState } from "react";

import { useStream } from "../stream/StreamContext";
import { AgentCard } from "../workers/AgentCard";
import { AgentDetails } from "../workers/AgentDetails";
import { useWorkers } from "../workers/queries";

export function WorkersPage() {
  const { snapshot, status } = useStream();
  const workers = useWorkers();
  const versions = new Map((workers.data ?? []).map((w) => [w.id, w.version]));
  // Открытая панель хранит только id: цифры берутся из свежего снимка и обновляются на глазах
  const [openId, setOpenId] = useState<number | null>(null);
  const selected = snapshot?.workers.find((w) => w.id === openId) ?? null;

  return (
    <Stack>
      <Title order={2}>Агенты</Title>
      {!snapshot && status === "offline" && <Alert color="red">Нет связи с сервером.</Alert>}
      {!snapshot && status !== "offline" && <Text c="dimmed">Ждём первые данные…</Text>}
      {snapshot && snapshot.workers.length === 0 && <Text c="dimmed">Агентов пока нет.</Text>}
      {snapshot && (
        <SimpleGrid cols={{ base: 1, md: 2, xl: 3 }}>
          {snapshot.workers.map((w) => (
            <AgentCard key={w.id} worker={w} onDetails={() => setOpenId(w.id)} />
          ))}
        </SimpleGrid>
      )}

      <Drawer
        opened={selected !== null}
        onClose={() => setOpenId(null)}
        position="right"
        size="min(100vw, 460px)"
        title={
          selected ? (
            <Text fw={700} fz="lg">
              {selected.name}
            </Text>
          ) : null
        }
      >
        {selected && <AgentDetails worker={selected} version={versions.get(selected.id) ?? null} />}
      </Drawer>
    </Stack>
  );
}
