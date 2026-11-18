import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { api, unwrap } from "../api/client";
import { showError, showSuccess } from "../api/notify";
import type { components } from "../api/schema";

export type ServerOut = components["schemas"]["ServerOut"];
export type ServerPatch = components["schemas"]["ServerPatchRequest"];

export const serverKeys = { all: ["servers"] as const };

// Пока идёт установка, ход виден в журнале: обновляем часто, иначе редко
const BUSY_REFETCH_MS = 1500;
const IDLE_REFETCH_MS = 10_000;

export function useServers(options: { enabled?: boolean } = {}) {
  return useQuery({
    queryKey: serverKeys.all,
    enabled: options.enabled ?? true,
    queryFn: () => unwrap(api.GET("/api/servers")),
    refetchInterval: (query) =>
      query.state.data?.some((s) => s.status === "deploying") ? BUSY_REFETCH_MS : IDLE_REFETCH_MS,
  });
}

function useServerMutation<V, R>(run: (variables: V) => Promise<R>, success: (variables: V) => string | null) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: run,
    onSuccess: (_data, variables) => {
      const message = success(variables);
      if (message) showSuccess(message);
      void queryClient.invalidateQueries({ queryKey: serverKeys.all });
    },
    onError: (error) => {
      showError(error);
      void queryClient.invalidateQueries({ queryKey: serverKeys.all });
    },
  });
}

export function useCreateServer() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (body: components["schemas"]["ServerCreateRequest"]) => unwrap(api.POST("/api/servers", { body })),
    onSuccess: () => void queryClient.invalidateQueries({ queryKey: serverKeys.all }),
  });
}

export const useCheckServer = () =>
  useServerMutation(
    (id: number) => unwrap(api.POST("/api/servers/{server_id}/check", { params: { path: { server_id: id } } })),
    () => null, // итог проверки виден на карточке: статус, отпечаток или ошибка
  );

export const useTrustHostKey = () =>
  useServerMutation(
    ({ id, fingerprint }: { id: number; fingerprint: string }) =>
      unwrap(
        api.POST("/api/servers/{server_id}/trust-host-key", {
          params: { path: { server_id: id } },
          body: { fingerprint },
        }),
      ),
    () => "Отпечаток подтверждён: теперь сервер можно проверить и развернуть на нём агента",
  );

export const useDeployServer = () =>
  useServerMutation(
    (id: number) => unwrap(api.POST("/api/servers/{server_id}/deploy", { params: { path: { server_id: id } } })),
    () => "Установка началась: ход виден в журнале сервера",
  );

export const usePatchServer = () =>
  useServerMutation(
    ({ id, body }: { id: number; body: ServerPatch }) =>
      unwrap(api.PATCH("/api/servers/{server_id}", { params: { path: { server_id: id } }, body })),
    () => "Сохранено",
  );

export const useDeleteServer = () =>
  useServerMutation(
    (id: number) => unwrap(api.DELETE("/api/servers/{server_id}", { params: { path: { server_id: id } } })),
    () => "Сервер забыт (установленный агент на нём продолжает работать)",
  );
