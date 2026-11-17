import { Button, Group, Modal, Text } from "@mantine/core";
import { useDisclosure } from "@mantine/hooks";

import { Can } from "../auth/Can";
import { actionsFor } from "./actions";
import type { JobAction } from "./actions";
import { useJobAction } from "./queries";

interface Props {
  jobId: number;
  jobName: string;
  status: string;
  size?: "xs" | "sm" | "md";
}

/** Кнопки Пауза / Продолжить / Стоп / Запустить. Видны оператору и администратору; стоп
 * спрашивает подтверждение. Сервер всё равно проверит роль и допустимость перехода. */
export function JobControls({ jobId, jobName, status, size = "sm" }: Props) {
  const mutation = useJobAction();
  const [confirming, { open, close }] = useDisclosure();
  const actions = actionsFor(status);
  if (actions.length === 0) return null;

  const run = (action: JobAction) => mutation.mutate({ id: jobId, action });

  return (
    <Can min="operator">
      <Group gap="xs">
        {actions.map((a) => (
          <Button
            key={a.action}
            size={size}
            variant={a.action === "stop" ? "light" : "filled"}
            color={a.action === "stop" ? "red" : undefined}
            loading={mutation.isPending && mutation.variables?.action === a.action}
            disabled={mutation.isPending}
            onClick={a.confirm ? open : () => run(a.action)}
          >
            {a.label}
          </Button>
        ))}
      </Group>
      <Modal opened={confirming} onClose={close} title="Остановить задание?" centered>
        <Text size="sm">
          Задание «{jobName}» будет остановлено. Блоки в работе вернутся в очередь, позже его можно
          продолжить с того же места.
        </Text>
        <Group justify="flex-end" mt="md">
          <Button variant="default" onClick={close}>
            Отмена
          </Button>
          <Button
            color="red"
            onClick={() => {
              close();
              run("stop");
            }}
          >
            Остановить
          </Button>
        </Group>
      </Modal>
    </Can>
  );
}
