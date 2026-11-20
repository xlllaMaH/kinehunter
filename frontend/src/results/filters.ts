import type { components } from "../api/schema";
import { toInt } from "../jobs/createBody";

export type ItemStatus = components["schemas"]["ItemStatus"];

/** Значения фильтров над таблицей результатов (числа пока строкой, как их печатает человек). */
export interface ItemFilters {
  statuses: string[];
  idFrom: string;
  idTo: string;
  title: string;
}

export const EMPTY_FILTERS: ItemFilters = { statuses: [], idFrom: "", idTo: "", title: "" };

export const ITEMS_PAGE_SIZE = 50;

const isId = (s: string): boolean => /^\s*\d+\s*$/.test(s);

/** Подсказка по полю id, если в нём не число; иначе null. Пустое поле допустимо. */
export function idProblem(value: string): string | null {
  return value.trim() === "" || isId(value) ? null : "Нужно целое число";
}

/** Фильтры в параметры запроса. Неверные или пустые поля просто не отправляются. */
export function buildItemQuery(f: ItemFilters, page: number) {
  const idFrom = isId(f.idFrom) ? toInt(f.idFrom) : undefined;
  const idTo = isId(f.idTo) ? toInt(f.idTo) : undefined;
  const title = f.title.trim();
  return {
    limit: ITEMS_PAGE_SIZE,
    offset: page * ITEMS_PAGE_SIZE,
    ...(f.statuses.length > 0 ? { status: f.statuses as ItemStatus[] } : {}),
    ...(idFrom !== undefined ? { id_from: idFrom } : {}),
    ...(idTo !== undefined ? { id_to: idTo } : {}),
    ...(title ? { title } : {}),
  };
}

/** Адрес выгрузки CSV с теми же фильтрами (отдаётся целиком, без постраничного вывода). */
export function csvHref(jobId: number, f: ItemFilters): string {
  const query = buildItemQuery(f, 0);
  const params = new URLSearchParams({ format: "csv" });
  for (const status of query.status ?? []) params.append("status", status);
  if (query.id_from !== undefined) params.set("id_from", String(query.id_from));
  if (query.id_to !== undefined) params.set("id_to", String(query.id_to));
  if (query.title) params.set("title", query.title);
  return `/api/jobs/${jobId}/items?${params.toString()}`;
}
