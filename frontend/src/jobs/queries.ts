import { notifications } from "@mantine/notifications";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { ApiError, api, unwrap } from "../api/client";
import { ACTION_DONE } from "./actions";
import type { JobAction } from "./actions";

export const jobKeys = {
  all: ["jobs"] as const,
  detail: (id: number) => ["jobs", "detail", id] as const,
};

/** Карточка задания (диапазон, лимиты, агенты). Статус и цифры живут в потоке SSE, не здесь. */
export function useJob(id: number) {
  return useQuery({
    queryKey: jobKeys.detail(id),
    queryFn: () => unwrap(api.GET("/api/jobs/{job_id}", { params: { path: { job_id: id } } })),
    staleTime: 30_000,
  });
}

const PATHS = {
  start: "/api/jobs/{job_id}/start",
  resume: "/api/jobs/{job_id}/resume",
  pause: "/api/jobs/{job_id}/pause",
  stop: "/api/jobs/{job_id}/stop",
} as const;

/** Старт, пауза, продолжение, стоп. После успеха обновляет запросы по заданиям; статус в живых
 * цифрах поменяется со следующим снимком потока. Ошибку показывает уведомлением. */
export function useJobAction() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ id, action }: { id: number; action: JobAction }) =>
      unwrap(api.POST(PATHS[action], { params: { path: { job_id: id } } })),
    onSuccess: (_data, { action }) => {
      notifications.show({ color: "green", message: ACTION_DONE[action] });
      // не ждём обновления: кнопки освобождаются сразу после ответа на команду
      void queryClient.invalidateQueries({ queryKey: jobKeys.all });
    },
    onError: (error) => {
      const message = error instanceof ApiError ? error.message : "Нет связи с сервером";
      notifications.show({ color: "red", title: "Не получилось", message });
    },
  });
}
