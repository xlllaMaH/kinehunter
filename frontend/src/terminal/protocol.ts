// Протокол терминала (9.06): браузер шлёт JSON {t:"i", d} и {t:"r", c, r}, сервер шлёт вывод
// бинарными кадрами и в конце текстовое {t:"x", reason}.

export function encodeInput(data: string): string {
  return JSON.stringify({ t: "i", d: data });
}

export function encodeResize(cols: number, rows: number): string {
  return JSON.stringify({ t: "r", c: cols, r: rows });
}

export type ServerEvent = { kind: "closed"; reason: string };

/** Текстовое сообщение сервера или null, если оно непонятно (неизвестное игнорируем). */
export function parseServerEvent(raw: string): ServerEvent | null {
  try {
    const data = JSON.parse(raw) as { t?: unknown; reason?: unknown };
    if (data.t === "x" && typeof data.reason === "string") return { kind: "closed", reason: data.reason };
  } catch {
    // не JSON: игнорируем
  }
  return null;
}

/** Адрес WebSocket на том же сервере, откуда открыта страница (wss для https). */
export function terminalUrl(
  location: { protocol: string; host: string },
  serverId: number,
  cols: number,
  rows: number,
) {
  const scheme = location.protocol === "https:" ? "wss:" : "ws:";
  return `${scheme}//${location.host}/api/servers/${serverId}/terminal?cols=${cols}&rows=${rows}`;
}

export const CLOSE_REASONS: Record<string, string> = {
  client_closed: "Сессия закрыта",
  process_exit: "Оболочка на сервере завершилась",
  idle_timeout: "Сессия закрыта: 10 минут без ввода",
  max_duration: "Сессия закрыта: достигнут предел времени (8 часов)",
  revoked: "Сессия закрыта: у вас больше нет прав администратора",
  connection_lost: "Связь с сервером потеряна",
  host_key_unconfirmed: "Сначала подтвердите отпечаток сервера на странице «Серверы»",
  credentials_unavailable: "Доступ к серверу не расшифровывается: проверьте CREDENTIALS_KEY",
  too_many_sessions: "Слишком много открытых терминалов, закройте лишние",
  auth_failed: "Сервер отклонил вход по сохранённому паролю или ключу",
  host_key_mismatch: "Отпечаток сервера изменился: проверьте его на странице «Серверы»",
  unreachable: "Сервер недоступен: сеть или порт SSH",
  timeout: "Сервер не ответил вовремя",
  bad_key: "Сохранённый ключ не читается",
  error: "Сессия завершилась с ошибкой",
};

export function closeMessage(reason: string): string {
  return CLOSE_REASONS[reason] ?? `Сессия закрыта (${reason})`;
}
