import { Button, Group, Modal, Stack, Text } from "@mantine/core";

import { useDeleteMedia } from "./queries";
import type { MediaOut } from "./queries";

interface Props {
  video: MediaOut | null;
  onClose: () => void;
}

/** Подтверждение удаления видео: оно исчезает из хранилища насовсем, отменить нельзя. */
export function DeleteVideoModal({ video, onClose }: Props) {
  const mutation = useDeleteMedia();
  const title = video ? (video.title ?? `Видео ${video.external_id}`) : "";
  return (
    <Modal opened={video !== null} onClose={onClose} title="Удалить видео?" centered>
      <Stack gap="xs">
        <Text size="sm">
          «{title}» (id {video?.external_id}) будет безвозвратно удалено из хранилища вместе с
          превью. Задания, в которых оно найдено, не меняются. Запись об удалении сохранится в
          журнале аудита.
        </Text>
      </Stack>
      <Group justify="flex-end" mt="md">
        <Button variant="default" onClick={onClose}>
          Отмена
        </Button>
        <Button
          color="red"
          loading={mutation.isPending}
          onClick={() => {
            if (video) mutation.mutate(video.external_id, { onSettled: onClose });
          }}
        >
          Удалить видео
        </Button>
      </Group>
    </Modal>
  );
}
