/** Как часто продлевать сессию, пока человек работает. Токен живёт 30 минут, запас большой. */
export const KEEP_ALIVE_INTERVAL_MS = 5 * 60 * 1000;

const RETRY_AFTER_MS = 30 * 1000;
const ACTIVITY_EVENTS = ["pointerdown", "keydown"] as const;

interface Options {
  intervalMs?: number;
  now?: () => number;
  target?: Window;
}

/**
 * Продлевает сессию по действиям человека: клик или нажатие клавиши, и возвращение на вкладку.
 * Не чаще раза в `intervalMs`. Фоновые обновления дашборда и SSE действиями не считаются, поэтому
 * забытая вкладка сама выйдет. Возвращает функцию, которая всё отключает.
 * Сетевой сбой не страшен: через 30 секунд следующее действие попробует снова. 401 обработает
 * общий обработчик «сессия кончилась».
 */
export function startKeepAlive(refresh: () => Promise<unknown>, options: Options = {}): () => void {
  const { intervalMs = KEEP_ALIVE_INTERVAL_MS, now = Date.now, target = window } = options;
  let lastAt = now(); // вход или проверка сессии только что произошли
  let inFlight = false;

  const touch = () => {
    if (inFlight || now() - lastAt < intervalMs) return;
    inFlight = true;
    lastAt = now();
    refresh()
      .catch(() => {
        lastAt = now() - intervalMs + RETRY_AFTER_MS; // не вышло: повтор через полминуты
      })
      .finally(() => {
        inFlight = false;
      });
  };
  const onVisible = () => {
    if (document.visibilityState === "visible") touch();
  };

  for (const name of ACTIVITY_EVENTS) target.addEventListener(name, touch, { passive: true });
  document.addEventListener("visibilitychange", onVisible);
  return () => {
    for (const name of ACTIVITY_EVENTS) target.removeEventListener(name, touch);
    document.removeEventListener("visibilitychange", onVisible);
  };
}
