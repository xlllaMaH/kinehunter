import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { api, unwrap } from "../api/client";
import { showError, showSuccess } from "../api/notify";
import type { components } from "../api/schema";

export type WorkerOut = components["schemas"]["WorkerOut"];

export const workerKeys = { all: ["workers"] as const };

/** Агенты с последним снимком из heartbeat. Живые цифры идут по SSE, а этот запрос нужен там,
 * где нужны id и версия (форма задания, привязка агентов, страница агентов). */
export function useWorkers(options: { refetchMs?: number } = {}) {
  return useQuery({
    queryKey: workerKeys.all,
    queryFn: () => unwrap(api.GET("/api/workers")),
    staleTime: 5_000,
    refetchInterval: options.refetchMs,
  });
}

/** Потоки агента и отключение или возврат агента. Агент узнаёт новое значение из heartbeat. */
export function usePatchWorker(workerId: number) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (body: components["schemas"]["WorkerPatchRequest"]) =>
      unwrap(
        api.PATCH("/api/workers/{worker_id}", {
          params: { path: { worker_id: workerId } },
          body,
        }),
      ),
    onSuccess: (_data, body) => {
      showSuccess(
        body.enabled === false
          ? "Агент отключён: новых блоков он не получит"
          : body.enabled === true
            ? "Агент возвращён в работу"
            : "Потоки сохранены, агент применит их со следующим heartbeat",
      );
      void queryClient.invalidateQueries({ queryKey: workerKeys.all });
    },
    onError: (error) => showError(error),
  });
}

/** Ротация токена агента (admin). Сам токен до браузера не доходит: агент заберёт его в heartbeat. */
export function useRotateToken(workerId: number) {
  return useMutation({
    mutationFn: () =>
      unwrap(
        api.POST("/api/workers/{worker_id}/rotate-token", {
          params: { path: { worker_id: workerId } },
        }),
      ),
    onSuccess: () =>
      showSuccess("Токен заменён: агент получит новый со следующим heartbeat"),
    onError: (error) => showError(error),
  });
}

/** Удаление агента (admin): запись и привязки, видео и результаты остаются. Работающего агента
 * сервер не удаляет (409): сначала остановите службу на сервере или отключите агента. */
export function useDeleteWorker(workerId: number) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: () =>
      unwrap(
        api.DELETE("/api/workers/{worker_id}", {
          params: { path: { worker_id: workerId } },
        }),
      ),
    onSuccess: () => {
      showSuccess("Агент удалён");
      void queryClient.invalidateQueries({ queryKey: workerKeys.all });
    },
    onError: (error) => showError(error),
  });
}
