import { Stack, Text, Title } from "@mantine/core";

import { useAuth } from "../auth/AuthContext";
import { AuditView } from "../logs/AuditView";

/** Журнал аудита: страница только для администратора. Пункт меню скрыт для остальных, а сервер
 * всё равно ответил бы 403, поэтому здесь просто сообщение. */
export function AuditPage() {
  const { can } = useAuth();
  return (
    <Stack>
      <Title order={2}>Аудит</Title>
      {can("admin") ? <AuditView /> : <Text c="dimmed">Журнал аудита доступен только администратору.</Text>}
    </Stack>
  );
}
