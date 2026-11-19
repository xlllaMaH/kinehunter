import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { api, unwrap } from "../api/client";
import { showError, showSuccess } from "../api/notify";
import type { components } from "../api/schema";

export type MediaOut = components["schemas"]["MediaOut"];

export const MEDIA_PAGE_SIZE = 24;

export interface MediaFilters {
  /** Название или id, как ввёл человек. */
  query: string;
  /** Показывать и те, что лежат только на агенте (в хранилище их нет, смотреть нельзя). */
  showUnavailable: boolean;
}

export const EMPTY_MEDIA_FILTERS: MediaFilters = {
  query: "",
  showUnavailable: false,
};

/** Параметры запроса: пустой поиск не отправляется, «доступные» это значение по умолчанию сервера. */
export function buildMediaQuery(filters: MediaFilters, page: number) {
  const q = filters.query.trim();
  return {
    limit: MEDIA_PAGE_SIZE,
    offset: page * MEDIA_PAGE_SIZE,
    available: !filters.showUnavailable,
    ...(q ? { q } : {}),
  };
}

export function useMedia(filters: MediaFilters, page: number) {
  return useQuery({
    queryKey: ["media", filters, page],
    queryFn: () =>
      unwrap(
        api.GET("/api/media", {
          params: { query: buildMediaQuery(filters, page) },
        }),
      ),
    // Видео появляются, пока агенты качают и заливают: перечитываем раз в 10 с
    refetchInterval: 10_000,
    placeholderData: (previous) => previous,
  });
}

/** Удаление видео насовсем (operator и выше): из хранилища и каталога. Необратимо. */
export function useDeleteMedia() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (externalId: number) =>
      unwrap(
        api.DELETE("/api/media/{external_id}", {
          params: { path: { external_id: externalId } },
        }),
      ),
    onSuccess: () => {
      showSuccess("Видео удалено");
      void queryClient.invalidateQueries({ queryKey: ["media"] });
    },
    onError: (error) => showError(error),
  });
}

/** Ссылка на просмотр: выдаётся при открытии плеера (живёт час) и не кэшируется. */
export function usePlayLink(externalId: number | null) {
  return useQuery({
    queryKey: ["media-play", externalId],
    queryFn: () =>
      unwrap(
        api.GET("/api/media/{external_id}/play", {
          params: { path: { external_id: externalId ?? 0 } },
        }),
      ),
    enabled: externalId !== null,
    gcTime: 0,
    staleTime: 0,
    retry: false,
  });
}

export type StorageOut = components["schemas"]["StorageOut"];

/** Занятое место в хранилище видео для полоски в боковой панели. Меняется только при заливке и
 * удалении видео, поэтому раз в минуту хватает. */
export function useStorage() {
  return useQuery({
    queryKey: ["media", "storage"] as const,
    queryFn: () => unwrap(api.GET("/api/media/storage")),
    staleTime: 30_000,
    refetchInterval: 60_000,
  });
}
