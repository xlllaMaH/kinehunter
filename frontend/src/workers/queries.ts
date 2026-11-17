import { useQuery } from "@tanstack/react-query";

import { api, unwrap } from "../api/client";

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
