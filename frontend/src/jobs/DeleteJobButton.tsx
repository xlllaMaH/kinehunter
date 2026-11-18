import { Button, Group, Modal, Stack, Text } from "@mantine/core";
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

  const run = (purgeVideos: boolean) =>
    mutation.mutate(
      { id: jobId, purgeVideos },
      {
        onSuccess: () => {
          close();
          onDeleted?.();
        },
        onError: close,
      },
    );

  return (
    <Can min="admin">
      <Button size={size} variant="subtle" color="red" onClick={open}>
        Удалить
      </Button>
      <Modal opened={confirming} onClose={close} title="Удалить задание?" centered>
        <Stack gap="xs">
          <Text size="sm">
            Задание «{jobName}» будет удалено вместе с блоками, результатами и событиями. Отменить
            это нельзя. Запись об удалении сохранится в журнале аудита.
          </Text>
          <Text size="sm">
            <b>Удалить задание:</b> скачанные видео останутся в «Загрузках».
          </Text>
          <Text size="sm">
            <b>Удалить вместе с видео:</b> видео этого задания и их превью будут безвозвратно
            удалены из хранилища. Копии на агентах стираются самими агентами после заливки.
          </Text>
        </Stack>
        <Group justify="flex-end" mt="md" gap="xs">
          <Button variant="default" onClick={close}>
            Отмена
          </Button>
          <Button
            color="red"
            variant="light"
            disabled={mutation.isPending}
            onClick={() => run(false)}
          >
            Удалить задание
          </Button>
          <Button color="red" loading={mutation.isPending} onClick={() => run(true)}>
            Удалить вместе с видео
          </Button>
        </Group>
      </Modal>
    </Can>
  );
}
