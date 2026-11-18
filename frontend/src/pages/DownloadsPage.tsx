import {
  Badge,
  Box,
  Button,
  Card,
  Group,
  Pagination,
  SimpleGrid,
  Stack,
  Switch,
  Text,
  TextInput,
  Title,
  Tooltip,
  UnstyledButton,
} from "@mantine/core";
import { useDebouncedValue } from "@mantine/hooks";
import { useState } from "react";

import { Can } from "../auth/Can";
import { formatBytes, formatDateTime, formatInt } from "../format";
import { DeleteVideoModal } from "../media/DeleteVideoModal";
import { PlayerModal } from "../media/PlayerModal";
import { EMPTY_MEDIA_FILTERS, MEDIA_PAGE_SIZE, useMedia } from "../media/queries";
import type { MediaFilters, MediaOut } from "../media/queries";

// Запасная картинка: значок «играть» на спокойном фоне (нет превью или оно не загрузилось)
function PreviewPlaceholder() {
  return (
    <Box
      data-testid="preview-placeholder"
      style={{
        width: "100%",
        aspectRatio: "16 / 9",
        display: "grid",
        placeItems: "center",
        background: "var(--mantine-color-default-hover)",
        color: "var(--mantine-color-dimmed)",
      }}
    >
      <svg width="40" height="40" viewBox="0 0 24 24" fill="none" aria-hidden="true">
        <circle cx="12" cy="12" r="10" stroke="currentColor" strokeWidth="1.5" />
        <path d="M10 8.5v7l6-3.5-6-3.5z" fill="currentColor" />
      </svg>
    </Box>
  );
}

function Preview({ video, title }: { video: MediaOut; title: string }) {
  // Если картинка не загрузилась (ссылка устарела, файла нет), остаётся значок
  const [broken, setBroken] = useState(false);
  if (!video.thumbnail_url || broken) return <PreviewPlaceholder />;
  return (
    <img
      src={video.thumbnail_url}
      alt={`Превью: ${title}`}
      loading="lazy"
      onError={() => setBroken(true)}
      style={{ width: "100%", aspectRatio: "16 / 9", objectFit: "cover", display: "block" }}
    />
  );
}

function VideoCard({
  video,
  onPlay,
  onDelete,
}: {
  video: MediaOut;
  onPlay: (video: MediaOut) => void;
  onDelete: (video: MediaOut) => void;
}) {
  const title = video.title ?? `Видео ${video.external_id}`;
  return (
    <Card withBorder padding="md" data-video={video.external_id} opacity={video.available ? 1 : 0.65}>
      <Card.Section mb="sm">
        {video.available ? (
          <UnstyledButton
            onClick={() => onPlay(video)}
            aria-label={`Смотреть: ${title}`}
            style={{ display: "block", width: "100%" }}
          >
            <Preview video={video} title={title} />
          </UnstyledButton>
        ) : (
          <Preview video={video} title={title} />
        )}
      </Card.Section>
      <Stack gap="xs" h="100%" justify="space-between">
        <Stack gap={4}>
          <Group justify="space-between" wrap="nowrap" align="flex-start">
            <Text fw={600} lineClamp={2} title={title} style={{ wordBreak: "break-word" }}>
              {title}
            </Text>
            {!video.available && (
              <Badge color="gray" variant="light" style={{ flexShrink: 0 }}>
                только на агенте
              </Badge>
            )}
          </Group>
          <Text size="xs" c="dimmed">
            id {video.external_id} · {formatBytes(video.size)}
          </Text>
          <Text size="xs" c="dimmed">
            {video.worker ? `агент ${video.worker} · ` : ""}
            {formatDateTime(video.uploaded_at ?? video.downloaded_at)}
          </Text>
        </Stack>
        <Group gap="xs" wrap="nowrap">
          <Tooltip
            label="Файл ещё не залит в хранилище: он лежит только на агенте"
            disabled={video.available}
            withArrow
          >
            {/* data-disabled вместо disabled: подсказка у отключённой кнопки иначе не показывается */}
            <Button
              size="xs"
              style={{ flex: 1 }}
              variant={video.available ? "filled" : "default"}
              data-disabled={video.available ? undefined : true}
              onClick={video.available ? () => onPlay(video) : undefined}
              aria-disabled={!video.available}
            >
              Смотреть
            </Button>
          </Tooltip>
          {video.available && (
            <Can min="operator">
              <Button
                size="xs"
                variant="subtle"
                color="red"
                onClick={() => onDelete(video)}
                aria-label={`Удалить: ${title}`}
              >
                Удалить
              </Button>
            </Can>
          )}
        </Group>
      </Stack>
    </Card>
  );
}

/** Скачанные видео: поиск по названию или id, просмотр в браузере. Поиск и права на сервере. */
export function DownloadsPage() {
  const [filters, setFilters] = useState<MediaFilters>(EMPTY_MEDIA_FILTERS);
  const [page, setPage] = useState(0);
  const [playing, setPlaying] = useState<MediaOut | null>(null);
  const [deleting, setDeleting] = useState<MediaOut | null>(null);
  // Поиск не шлёт запрос на каждую букву
  const [debouncedQuery] = useDebouncedValue(filters.query, 400);
  const { data, isLoading, error } = useMedia({ ...filters, query: debouncedQuery }, page);

  const update = (patch: Partial<MediaFilters>) => {
    setFilters((f) => ({ ...f, ...patch }));
    setPage(0);
  };
  const pages = data ? Math.max(1, Math.ceil(data.total / MEDIA_PAGE_SIZE)) : 1;

  return (
    <Stack>
      <Title order={2}>Загрузки</Title>
      <Group align="flex-end" wrap="wrap">
        <TextInput
          label="Поиск"
          placeholder="Название или id"
          value={filters.query}
          onChange={(e) => update({ query: e.currentTarget.value })}
          style={{ flex: "1 1 260px", maxWidth: 480 }}
        />
        <Switch
          label="Показывать и те, что только на агенте"
          checked={filters.showUnavailable}
          onChange={(e) => update({ showUnavailable: e.currentTarget.checked })}
          pb={6}
        />
      </Group>

      <Text size="sm" c="dimmed" data-testid="media-total">
        {data ? `Найдено видео: ${formatInt(data.total)}` : ""}
      </Text>
      {error && <Text c="red">Не удалось загрузить список</Text>}
      {isLoading && <Text c="dimmed">Загрузка…</Text>}
      {data && data.items.length === 0 && (
        <Text c="dimmed">
          {debouncedQuery.trim()
            ? "Ничего не нашли. Попробуйте другое название или id."
            : "Скачанных видео пока нет. Они появятся здесь, когда агенты скачают и зальют файлы в хранилище."}
        </Text>
      )}
      {data && data.items.length > 0 && (
        <SimpleGrid cols={{ base: 1, xs: 2, md: 3, xl: 4 }}>
          {data.items.map((video) => (
            <VideoCard key={video.external_id} video={video} onPlay={setPlaying} onDelete={setDeleting} />
          ))}
        </SimpleGrid>
      )}
      {pages > 1 && (
        <Pagination total={pages} value={page + 1} onChange={(p) => setPage(p - 1)} />
      )}
      <PlayerModal video={playing} onClose={() => setPlaying(null)} />
      <DeleteVideoModal video={deleting} onClose={() => setDeleting(null)} />
    </Stack>
  );
}
