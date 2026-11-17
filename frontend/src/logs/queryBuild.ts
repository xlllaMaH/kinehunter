import type { components } from "../api/schema";

export type EventLevel = components["schemas"]["EventLevel"];
export type OperationResult = components["schemas"]["OperationResult"];

export const LOG_PAGE_SIZE = 50;

/** Значение поля `datetime-local` («2026-11-17T10:30», местное время) в ISO для API. */
export function toIso(local: string): string | undefined {
  if (!local.trim()) return undefined;
  const date = new Date(local);
  return Number.isNaN(date.getTime()) ? undefined : date.toISOString();
}

const isId = (s: string) => /^\s*\d+\s*$/.test(s);

/** Подсказка к полю с числом: пустое допустимо, иначе нужно целое число. */
export function numberProblem(value: string): string | null {
  return value.trim() === "" || isId(value) ? null : "Нужно целое число";
}

const num = (s: string): number | undefined => (isId(s) ? Number.parseInt(s, 10) : undefined);

export interface EventFilters {
  levels: string[];
  results: string[];
  operation: string;
  workerId: string;
  chunkId: string;
  externalId: string;
  from: string;
  to: string;
}

export const EMPTY_EVENT_FILTERS: EventFilters = {
  levels: [],
  results: [],
  operation: "",
  workerId: "",
  chunkId: "",
  externalId: "",
  from: "",
  to: "",
};

/** Фильтры событий в параметры запроса; пустые и неверные поля не отправляются. */
export function buildEventQuery(f: EventFilters, page: number) {
  const workerId = num(f.workerId);
  const chunkId = num(f.chunkId);
  const externalId = num(f.externalId);
  const op = f.operation.trim();
  const ts_from = toIso(f.from);
  const ts_to = toIso(f.to);
  return {
    limit: LOG_PAGE_SIZE,
    offset: page * LOG_PAGE_SIZE,
    ...(f.levels.length ? { level: f.levels as EventLevel[] } : {}),
    ...(f.results.length ? { result: f.results as OperationResult[] } : {}),
    ...(op ? { operation: op } : {}),
    // у workerId и chunkId на сервере ограничение «больше нуля»
    ...(workerId ? { worker_id: workerId } : {}),
    ...(chunkId ? { chunk_id: chunkId } : {}),
    ...(externalId !== undefined ? { external_id: externalId } : {}),
    ...(ts_from ? { ts_from } : {}),
    ...(ts_to ? { ts_to } : {}),
  };
}

export interface AuditFilters {
  username: string;
  action: string;
  results: string[];
  from: string;
  to: string;
}

export const EMPTY_AUDIT_FILTERS: AuditFilters = {
  username: "",
  action: "",
  results: [],
  from: "",
  to: "",
};

export function buildAuditQuery(f: AuditFilters, page: number) {
  const username = f.username.trim();
  const action = f.action.trim();
  const ts_from = toIso(f.from);
  const ts_to = toIso(f.to);
  return {
    limit: LOG_PAGE_SIZE,
    offset: page * LOG_PAGE_SIZE,
    ...(username ? { username } : {}),
    ...(action ? { action } : {}),
    ...(f.results.length ? { result: f.results as OperationResult[] } : {}),
    ...(ts_from ? { ts_from } : {}),
    ...(ts_to ? { ts_to } : {}),
  };
}
