import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { api, unwrap, unwrapResponse } from "../api/client";
import { showError, showSuccess } from "../api/notify";
import type { components } from "../api/schema";
import { ACTION_DONE } from "./actions";
import type { JobAction } from "./actions";
import type { JobCreate } from "./createBody";

export type JobDetail = components["schemas"]["JobDetail"];
export type JobLimits = components["schemas"]["JobLimits"];

export const jobKeys = {
  all: ["jobs"] as const,
  list: (status: string | null, page: number) => ["jobs", "list", status, page] as const,
  detail: (id: number) => ["jobs", "detail", id] as const,
};

export const JOBS_PAGE_SIZE = 20;

/** Карточка задания (диапазон, лимиты, агенты). Статус и цифры активных заданий живут в SSE. */
export function useJob(id: number, enabled = true) {
  return useQuery({
    enabled,
    queryKey: jobKeys.detail(id),
    queryFn: () => unwrap(api.GET("/api/jobs/{job_id}", { params: { path: { job_id: id } } })),
    staleTime: 30_000,
  });
}

/** Список заданий от новых к старым. Раз в 5 с перечитывается: так видны завершённые и новые. */
export function useJobs(status: string | null, page: number) {
  return useQuery({
    queryKey: jobKeys.list(status, page),
    queryFn: () =>
      unwrap(
        api.GET("/api/jobs", {
          params: {
            query: {
              limit: JOBS_PAGE_SIZE,
              offset: page * JOBS_PAGE_SIZE,
              ...(status ? { status: status as JobDetail["status"] } : {}),
            },
          },
        }),
      ),
    refetchInterval: 5_000,
    placeholderData: (previous) => previous,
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
      showSuccess(ACTION_DONE[action]);
      // не ждём обновления: кнопки освобождаются сразу после ответа на команду
      void queryClient.invalidateQueries({ queryKey: jobKeys.all });
    },
    onError: (error) => showError(error),
  });
}

/** Создание задания (форма «Новое задание»). Ошибку формы показывает сама форма. */
export function useCreateJob() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (body: JobCreate) => unwrap(api.POST("/api/jobs", { body })),
    onSuccess: (job) => {
      showSuccess(`Задание «${job.name}» создано`);
      void queryClient.invalidateQueries({ queryKey: jobKeys.all });
    },
  });
}

/** Лимиты и название на ходу. В `limits` уходят только изменённые поля, null снимает ограничение. */
export function usePatchJob(id: number) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (body: components["schemas"]["JobPatchRequest"]) =>
      unwrap(api.PATCH("/api/jobs/{job_id}", { params: { path: { job_id: id } }, body })),
    onSuccess: () => {
      showSuccess("Сохранено, агенты получат новые лимиты со следующим heartbeat");
      void queryClient.invalidateQueries({ queryKey: jobKeys.all });
    },
    onError: (error) => showError(error),
  });
}

/** Подключить агента к заданию (или поменять его потоки) и снять агента. */
export function useJobWorkers(jobId: number) {
  const queryClient = useQueryClient();
  const done = () => void queryClient.invalidateQueries({ queryKey: jobKeys.all });
  const assign = useMutation({
    mutationFn: ({ workerId, threads }: { workerId: number; threads: number | null }) =>
      unwrap(
        api.POST("/api/jobs/{job_id}/workers/{worker_id}", {
          params: { path: { job_id: jobId, worker_id: workerId } },
          body: { threads },
        }),
      ),
    onSuccess: done,
    onError: (error) => showError(error),
  });
  const unassign = useMutation({
    mutationFn: (workerId: number) =>
      unwrap(
        api.DELETE("/api/jobs/{job_id}/workers/{worker_id}", {
          params: { path: { job_id: jobId, worker_id: workerId } },
        }),
      ),
    onSuccess: done,
    onError: (error) => showError(error),
  });
  return { assign, unassign };
}

/** Удаление неактивного задания (только admin). С `purgeVideos` удаляются и видео задания. */
export function useDeleteJob() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({ id, purgeVideos }: { id: number; purgeVideos: boolean }) => {
      const { response } = await unwrapResponse(
        api.DELETE("/api/jobs/{job_id}", {
          params: { path: { job_id: id }, query: purgeVideos ? { purge_videos: true } : {} },
        }),
      );
      return { purgeVideos, videos: Number(response.headers.get("x-videos-deleted") ?? 0) };
    },
    onSuccess: ({ purgeVideos, videos }) => {
      showSuccess(
        purgeVideos ? `Задание удалено вместе с видео: ${videos}` : "Задание удалено, видео остались в «Загрузках»",
      );
      void queryClient.invalidateQueries({ queryKey: jobKeys.all });
      void queryClient.invalidateQueries({ queryKey: ["media"] });
    },
    onError: (error) => showError(error),
  });
}
