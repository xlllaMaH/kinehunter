import type { components } from "../api/schema";

export type JobCreate = components["schemas"]["JobCreateRequest"];

/** Значения полей формы «Новое задание». Числа хранятся строкой, пока человек печатает. */
export interface CreateFormValues {
  name: string;
  rangeStart: string;
  endless: boolean;
  rangeEnd: string;
  chunkSize: string;
  /** Выбранные агенты: id → потоки в этом задании (пусто = общие потоки агента). */
  workers: Record<number, string>;
  rps: string;
  threads: string;
  maxRuntimeMin: string;
  maxIds: string;
  maxMissingInARow: string;
  autostart: boolean;
}

export const EMPTY_FORM: CreateFormValues = {
  name: "",
  rangeStart: "0",
  endless: false,
  rangeEnd: "",
  chunkSize: "1000",
  workers: {},
  rps: "",
  threads: "",
  maxRuntimeMin: "",
  maxIds: "",
  maxMissingInARow: "",
  // По умолчанию без автозапуска: задание шлёт запросы на сайт, пусть запуск будет осознанным
  autostart: false,
};

export const toInt = (s: string): number | undefined => {
  const t = s.trim();
  return t === "" ? undefined : Number.parseInt(t, 10);
};
export const toNum = (s: string): number | undefined => {
  const t = s.trim().replace(",", ".");
  return t === "" ? undefined : Number(t);
};

export function positive(label: string, s: string, integer: boolean): string | null {
  if (s.trim() === "") return null;
  const n = integer ? toInt(s) : toNum(s);
  if (n === undefined || !Number.isFinite(n) || n <= 0) return `${label}: нужно число больше нуля`;
  if (integer && !/^\s*\d+\s*$/.test(s)) return `${label}: нужно целое число`;
  return null;
}

/** Мягкая проверка перед отправкой. Окончательно всё проверяет сервер и вернёт 422. */
export function validateCreate(v: CreateFormValues): Record<string, string> {
  const errors: Record<string, string> = {};
  if (!v.name.trim()) errors.name = "Введите название";
  const start = toInt(v.rangeStart);
  if (start === undefined || !/^\s*\d+\s*$/.test(v.rangeStart)) {
    errors.rangeStart = "Нужно целое число, не меньше нуля";
  }
  if (!v.endless) {
    const end = toInt(v.rangeEnd);
    if (end === undefined || !/^\s*\d+\s*$/.test(v.rangeEnd)) {
      errors.rangeEnd = "Укажите конец или выберите «без конца»";
    } else if (start !== undefined && end < start) {
      errors.rangeEnd = "Конец не может быть меньше начала";
    }
  }
  const checks: [string, string, string, boolean][] = [
    ["chunkSize", "Размер блока", v.chunkSize, true],
    ["rps", "Лимит RPS", v.rps, false],
    ["threads", "Потоки", v.threads, true],
    ["maxRuntimeMin", "Время", v.maxRuntimeMin, false],
    ["maxIds", "Лимит id", v.maxIds, true],
    ["maxMissingInARow", "Не найдено подряд", v.maxMissingInARow, true],
  ];
  for (const [key, label, value, integer] of checks) {
    const problem = positive(label, value, integer);
    if (problem) errors[key] = problem;
  }
  if (v.chunkSize.trim() === "") errors.chunkSize = "Укажите размер блока";
  for (const [id, threads] of Object.entries(v.workers)) {
    const problem = positive("Потоки агента", threads, true);
    if (problem) errors[`worker-${id}`] = problem;
  }
  return errors;
}

/** Тело POST /api/jobs из значений формы. Пустые поля не отправляются (действуют умолчания сервера). */
export function buildCreateBody(v: CreateFormValues): JobCreate {
  const limits: NonNullable<JobCreate["limits"]> = {};
  const rps = toNum(v.rps);
  if (rps !== undefined) limits.rps = rps;
  const threads = toInt(v.threads);
  if (threads !== undefined) limits.threads = threads;
  const minutes = toNum(v.maxRuntimeMin);
  if (minutes !== undefined) limits.max_runtime_s = Math.round(minutes * 60);
  const maxIds = toInt(v.maxIds);
  if (maxIds !== undefined) limits.max_ids = maxIds;
  const missing = toInt(v.maxMissingInARow);
  if (missing !== undefined) limits.max_missing_in_a_row = missing;

  return {
    name: v.name.trim(),
    range_start: toInt(v.rangeStart) ?? 0,
    range_end: v.endless ? null : (toInt(v.rangeEnd) ?? null),
    chunk_size: toInt(v.chunkSize) ?? 1000,
    limits,
    workers: Object.entries(v.workers).map(([id, t]) => ({
      worker_id: Number(id),
      threads: toInt(t) ?? null,
    })),
    autostart: v.autostart,
  };
}
