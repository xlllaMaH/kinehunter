import { Button, Group, Modal, Text } from "@mantine/core";
import { useDisclosure } from "@mantine/hooks";

import { Can } from "../auth/Can";
import { canDelete } from "./actions";
import { useDeleteJob } from "./queries";

interface Props {
  jobId: number;
  jobName: string;
  status: string;
  size?: "xs" | "sm" | "md";
  onDeleted?: () => void;
}

/** Кнопка «Удалить» с подтверждением. Видна только администратору и только у неактивных
 * заданий; сервер проверяет и роль, и статус сам. */
export function DeleteJobButton({ jobId, jobName, status, size = "sm", onDeleted }: Props) {
  const mutation = useDeleteJob();
  const [confirming, { open, close }] = useDisclosure();
  if (!canDelete(status)) return null;

  return (
    <Can min="admin">
      <Button size={size} variant="subtle" color="red" onClick={open}>
        Удалить
      </Button>
      <Modal opened={confirming} onClose={close} title="Удалить задание?" centered>
        <Text size="sm">
          Задание «{jobName}» будет удалено вместе с блоками, результатами и событиями. Отменить
          это нельзя. Скачанные файлы на агентах останутся на месте. Запись об удалении сохранится
          в журнале аудита.
        </Text>
        <Group justify="flex-end" mt="md">
          <Button variant="default" onClick={close}>
            Отмена
          </Button>
          <Button
            color="red"
            loading={mutation.isPending}
            onClick={() =>
              mutation.mutate(jobId, {
                onSuccess: () => {
                  close();
                  onDeleted?.();
                },
                onError: close,
              })
            }
          >
            Удалить
          </Button>
        </Group>
      </Modal>
    </Can>
  );
}
