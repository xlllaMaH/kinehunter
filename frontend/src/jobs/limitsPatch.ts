import { positive, toInt, toNum } from "./createBody";
import type { JobLimits } from "./queries";

/** Поля редактора лимитов на странице задания (строки, пока человек печатает). */
export interface LimitValues {
  rps: string;
  threads: string;
  maxRuntimeMin: string;
  maxIds: string;
  maxMissingInARow: string;
}

const str = (n: number | null | undefined): string => (n == null ? "" : String(n));

export function limitsToValues(limits: JobLimits): LimitValues {
  return {
    rps: str(limits.rps),
    threads: str(limits.threads),
    maxRuntimeMin: limits.max_runtime_s == null ? "" : String(limits.max_runtime_s / 60),
    maxIds: str(limits.max_ids),
    maxMissingInARow: str(limits.max_missing_in_a_row),
  };
}

export function validateLimits(v: LimitValues): Record<string, string> {
  const errors: Record<string, string> = {};
  const checks: [keyof LimitValues, string, boolean][] = [
    ["rps", "Лимит RPS", false],
    ["threads", "Потоки", true],
    ["maxRuntimeMin", "Время", false],
    ["maxIds", "Лимит id", true],
    ["maxMissingInARow", "Не найдено подряд", true],
  ];
  for (const [key, label, integer] of checks) {
    const problem = positive(label, v[key], integer);
    if (problem) errors[key] = problem;
  }
  return errors;
}

/** Только изменённые поля. Пустое поле, которое было заполнено, значит «снять ограничение» (null). */
export function buildLimitsPatch(current: JobLimits, v: LimitValues): JobLimits {
  const next: Record<keyof JobLimits, number | null> = {
    rps: toNum(v.rps) ?? null,
    threads: toInt(v.threads) ?? null,
    max_runtime_s: toNum(v.maxRuntimeMin) === undefined ? null : Math.round(toNum(v.maxRuntimeMin)! * 60),
    max_ids: toInt(v.maxIds) ?? null,
    max_missing_in_a_row: toInt(v.maxMissingInARow) ?? null,
  };
  const patch: Record<string, number | null> = {};
  for (const key of Object.keys(next) as (keyof JobLimits)[]) {
    const before = current[key] ?? null;
    if (next[key] !== before) patch[key] = next[key];
  }
  return patch as JobLimits;
}
