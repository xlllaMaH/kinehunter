// Только отображение: все цифры (скорость, ETA, проценты) приходят от сервера уже посчитанными.

const INT = new Intl.NumberFormat("ru-RU", { maximumFractionDigits: 0 });
const ONE = new Intl.NumberFormat("ru-RU", { maximumFractionDigits: 1 });
const BYTE_UNITS = ["Б", "КБ", "МБ", "ГБ", "ТБ"];

export function formatInt(value: number | null | undefined): string {
  return value == null ? "—" : INT.format(value);
}

export function formatNumber(value: number | null | undefined): string {
  return value == null ? "—" : ONE.format(value);
}

export function formatPercent(value: number | null | undefined): string {
  return value == null ? "—" : `${ONE.format(value)}%`;
}

export function formatBytes(value: number | null | undefined): string {
  if (value == null) return "—";
  let size = Math.max(0, value);
  let unit = 0;
  while (size >= 1024 && unit < BYTE_UNITS.length - 1) {
    size /= 1024;
    unit += 1;
  }
  return `${unit === 0 ? INT.format(size) : ONE.format(size)} ${BYTE_UNITS[unit]}`;
}

const MAX_ETA_S = 100 * 86400;

/** Время до конца: «45 с», «3 мин 20 с», «2 ч 5 мин», «1 д 4 ч». null: оценка неизвестна. */
export function formatEta(seconds: number | null | undefined): string {
  if (seconds == null || !Number.isFinite(seconds)) return "—";
  const s = Math.max(0, Math.round(seconds));
  // Больше ста суток это уже не оценка, а признак того, что задание почти стоит
  if (s > MAX_ETA_S) return "более 100 д";
  if (s < 60) return `${s} с`;
  const minutes = Math.floor(s / 60);
  if (s < 3600) return `${minutes} мин ${s % 60} с`;
  const hours = Math.floor(s / 3600);
  if (s < 86400) return `${hours} ч ${minutes % 60} мин`;
  return `${Math.floor(s / 86400)} д ${hours % 24} ч`;
}

export function formatDateTime(iso: string | null | undefined): string {
  if (!iso) return "—";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "—";
  return date.toLocaleString("ru-RU", { dateStyle: "short", timeStyle: "medium" });
}

/** «5 с назад», «3 мин назад»: насколько давно что-то было (для heartbeat). */
export function formatAgo(iso: string | null | undefined, now: number = Date.now()): string {
  if (!iso) return "нет данных";
  const then = new Date(iso).getTime();
  if (Number.isNaN(then)) return "нет данных";
  const s = Math.max(0, Math.round((now - then) / 1000));
  if (s < 60) return `${s} с назад`;
  if (s < 3600) return `${Math.floor(s / 60)} мин назад`;
  if (s < 86400) return `${Math.floor(s / 3600)} ч назад`;
  return `${Math.floor(s / 86400)} д назад`;
}
