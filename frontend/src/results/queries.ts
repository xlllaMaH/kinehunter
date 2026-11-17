import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { api, unwrap } from "../api/client";
import { showError, showSuccess } from "../api/notify";
import type { components } from "../api/schema";
import { jobKeys } from "../jobs/queries";
import { buildItemQuery } from "./filters";
import type { ItemFilters } from "./filters";

export type ItemOut = components["schemas"]["ItemOut"];

export function useItems(jobId: number, filters: ItemFilters, page: number) {
  return useQuery({
    queryKey: ["items", jobId, filters, page],
    queryFn: () =>
      unwrap(
        api.GET("/api/jobs/{job_id}/items", {
          params: { path: { job_id: jobId }, query: buildItemQuery(filters, page) },
        }),
      ),
    // Результаты появляются, пока задание идёт: перечитываем раз в 5 с
    refetchInterval: 5_000,
    placeholderData: (previous) => previous,
  });
}

/** «Повторить ошибочные»: ошибочные id возвращаются в проверку (завершённому заданию нельзя). */
export function useRetryItems(jobId: number) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: () =>
      unwrap(api.POST("/api/jobs/{job_id}/items/retry", { params: { path: { job_id: jobId } } })),
    onSuccess: (result) => {
      showSuccess(
        result.items_reset === 0 && result.chunks_reset === 0
          ? "Ошибочных id нет, повторять нечего"
          : `Вернули в проверку: id ${result.items_reset}, новых блоков ${result.chunks_created}, возвращённых блоков ${result.chunks_reset}`,
      );
      void queryClient.invalidateQueries({ queryKey: ["items", jobId] });
      void queryClient.invalidateQueries({ queryKey: jobKeys.all });
    },
    onError: (error) => showError(error),
  });
}
