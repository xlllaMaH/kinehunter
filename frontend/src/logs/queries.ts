import { useQuery } from "@tanstack/react-query";

import { api, unwrap } from "../api/client";
import type { components } from "../api/schema";
import { buildAuditQuery, buildEventQuery } from "./queryBuild";
import type { AuditFilters, EventFilters } from "./queryBuild";

export type EventOut = components["schemas"]["EventOut"];
export type AuditOut = components["schemas"]["AuditOut"];

/** Журнал задания от новых событий к старым. Перечитывается раз в 5 с. */
export function useEvents(jobId: number, filters: EventFilters, page: number) {
  return useQuery({
    queryKey: ["events", jobId, filters, page],
    queryFn: () =>
      unwrap(
        api.GET("/api/jobs/{job_id}/events", {
          params: { path: { job_id: jobId }, query: buildEventQuery(filters, page) },
        }),
      ),
    refetchInterval: 5_000,
    placeholderData: (previous) => previous,
  });
}

/** Журнал аудита (только администратор). */
export function useAudit(filters: AuditFilters, page: number, enabled: boolean) {
  return useQuery({
    queryKey: ["audit", filters, page],
    queryFn: () => unwrap(api.GET("/api/audit", { params: { query: buildAuditQuery(filters, page) } })),
    enabled,
    refetchInterval: 10_000,
    placeholderData: (previous) => previous,
  });
}
