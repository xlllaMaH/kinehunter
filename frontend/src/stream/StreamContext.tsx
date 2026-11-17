import { createContext, useContext, useEffect, useMemo, useState } from "react";
import type { ReactNode } from "react";

import { api } from "../api/client";
import { parseSnapshot } from "./types";
import type { Snapshot } from "./types";

/** connecting: ещё ничего не пришло; live: данные свежие; stale: соединение есть, но новых цифр
 * давно нет; offline: соединение оборвано, идёт переподключение. */
export type StreamStatus = "connecting" | "live" | "stale" | "offline";

interface StreamValue {
  status: StreamStatus;
  snapshot: Snapshot | null;
}

// Сервер шлёт снимок раз в 2 с: 8 с тишины считаем устареванием
export const STALE_AFTER_MS = 8000;
// Если браузер закрыл поток насовсем (например, 503), открываем заново через это время
export const REOPEN_AFTER_MS = 3000;
// Тишина дольше этого времени: поток считаем зависшим и открываем заново
export const FORCE_REOPEN_AFTER_MS = 15_000;
const TICK_MS = 2000;
const SESSION_CHECK_EVERY_MS = 10_000;

const StreamContext = createContext<StreamValue | null>(null);

export function StreamProvider({ children }: { children: ReactNode }) {
  const [snapshot, setSnapshot] = useState<Snapshot | null>(null);
  const [lastAt, setLastAt] = useState<number | null>(null);
  const [connected, setConnected] = useState(true);
  const [now, setNow] = useState(() => Date.now());

  useEffect(() => {
    let source: EventSource | null = null;
    let reopen: ReturnType<typeof setTimeout> | undefined;
    let lastSessionCheck = 0;
    let lastActivity = Date.now();
    let disposed = false;

    // EventSource не говорит, почему оборвался поток: если сессия кончилась, спросим /api/auth/me,
    // и клиент по 401 сам вернёт на экран входа.
    const checkSession = () => {
      if (Date.now() - lastSessionCheck < SESSION_CHECK_EVERY_MS) return;
      lastSessionCheck = Date.now();
      api.GET("/api/auth/me").catch(() => undefined);
    };

    const open = () => {
      if (disposed) return;
      const es = new EventSource("/api/stream");
      source = es;
      lastActivity = Date.now();
      es.onopen = () => setConnected(true);
      es.addEventListener("snapshot", (event) => {
        const parsed = parseSnapshot((event as MessageEvent<string>).data);
        if (!parsed) return;
        lastActivity = Date.now();
        setSnapshot(parsed);
        setLastAt(lastActivity);
        setConnected(true);
      });
      es.onerror = () => {
        setConnected(false);
        checkSession();
        // CLOSED: браузер сам не переподключится (ответ был не 200), делаем это сами
        if (es.readyState === EventSource.CLOSED) {
          es.close();
          reopen = setTimeout(open, REOPEN_AFTER_MS);
        }
      };
    };

    open();
    const tick = setInterval(() => {
      setNow(Date.now());
      // Соединение могло зависнуть молча (прокси или сеть не сообщили об обрыве): ни ошибки, ни
      // данных. Пинги сервера до страницы как события не доходят, поэтому по тишине открываем заново.
      if (source && Date.now() - lastActivity > FORCE_REOPEN_AFTER_MS) {
        source.close();
        clearTimeout(reopen);
        open();
      }
    }, TICK_MS);
    return () => {
      disposed = true;
      clearInterval(tick);
      clearTimeout(reopen);
      source?.close();
    };
  }, []);

  const value = useMemo<StreamValue>(() => {
    let status: StreamStatus;
    if (!connected) status = "offline";
    else if (lastAt === null) status = "connecting";
    else status = now - lastAt > STALE_AFTER_MS ? "stale" : "live";
    return { status, snapshot };
  }, [connected, lastAt, now, snapshot]);

  return <StreamContext.Provider value={value}>{children}</StreamContext.Provider>;
}

/** Живые цифры: последний снимок и состояние связи. Всё считает сервер, фронт только показывает. */
export function useStream(): StreamValue {
  const value = useContext(StreamContext);
  if (!value) throw new Error("useStream нужно вызывать внутри StreamProvider");
  return value;
}
