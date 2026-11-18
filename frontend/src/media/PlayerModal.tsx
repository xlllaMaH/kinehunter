import { Alert, Anchor, Button, Group, Loader, Modal, Stack, Text } from "@mantine/core";
import { useState } from "react";

import { ApiError } from "../api/client";
import { formatBytes } from "../format";
import { usePlayLink } from "./queries";
import type { MediaOut } from "./queries";

/** Человеческое объяснение отказа выдать ссылку (коды ответов сервера). */
export function playProblem(error: unknown): string {
  if (error instanceof ApiError) {
    if (error.code === "storage_disabled") return "Хранилище видео не настроено на сервере.";
    if (error.code === "not_uploaded") return "Файл ещё не залит в хранилище: он лежит только на агенте.";
    if (error.code === "media_not_found") return "Такого видео нет среди скачанных.";
  }
  return "Не удалось получить ссылку на видео.";
}

// Тело окна отдельным компонентом: у каждого видео своё состояние и своя ссылка (его сбрасывает key)
function PlayerBody({ video }: { video: MediaOut }) {
  const link = usePlayLink(video.external_id);
  const [broken, setBroken] = useState(false);

  return (
    <Stack>
      {link.isLoading && (
        <Group justify="center" p="xl">
          <Loader aria-label="Получаем ссылку" />
        </Group>
      )}
      {link.error && (
        <Alert color="red" role="alert">
          {playProblem(link.error)}
        </Alert>
      )}
      {link.data && (
        <>
          <video
            key={link.data.url}
            controls
            autoPlay
            preload="metadata"
            src={link.data.url}
            style={{ width: "100%", maxHeight: "70vh", background: "#000" }}
            data-testid="player"
            onError={() => setBroken(true)}
          />
          {broken && (
            <Alert color="orange" role="alert" title="Видео не проигрывается">
              <Stack gap="xs">
                <Text size="sm">
                  Файл мог быть удалён из хранилища, либо ссылка устарела (она живёт час).
                </Text>
                <Group>
                  <Button
                    size="xs"
                    variant="light"
                    onClick={() => {
                      setBroken(false);
                      void link.refetch();
                    }}
                  >
                    Запросить ссылку заново
                  </Button>
                </Group>
              </Stack>
            </Alert>
          )}
          <Group justify="space-between">
            <Text size="xs" c="dimmed">
              id {video.external_id} · {formatBytes(video.size)}
              {video.worker ? ` · скачано агентом ${video.worker}` : ""}
            </Text>
            <Anchor href={link.data.url} download={`video-${video.external_id}.mp4`} size="xs">
              Скачать файл
            </Anchor>
          </Group>
        </>
      )}
    </Stack>
  );
}

interface Props {
  video: MediaOut | null;
  onClose: () => void;
}

/** Плеер в окне: ссылка выдаётся сервером при открытии, браузер сам играет файл с перемоткой. */
export function PlayerModal({ video, onClose }: Props) {
  const title = video ? (video.title ?? `Видео ${video.external_id}`) : "";
  return (
    <Modal opened={video !== null} onClose={onClose} title={title} size="xl" centered>
      {video && <PlayerBody key={video.external_id} video={video} />}
    </Modal>
  );
}
