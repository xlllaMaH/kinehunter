import { useCallback, useState } from "react";

const KEY = "lab1.sidebar.collapsed";

function read(): boolean {
  try {
    return globalThis.localStorage.getItem(KEY) === "1";
  } catch {
    return false; // хранилище недоступно (приватное окно): панель просто развёрнута
  }
}

/** Свёрнута ли боковая панель; выбор запоминается в браузере этого человека. */
export function useRail(): [boolean, () => void] {
  const [collapsed, setCollapsed] = useState(read);
  const toggle = useCallback(() => {
    setCollapsed((prev) => {
      const next = !prev;
      try {
        globalThis.localStorage.setItem(KEY, next ? "1" : "0");
      } catch {
        // не страшно: на этой вкладке выбор работает, но не запомнится
      }
      return next;
    });
  }, []);
  return [collapsed, toggle];
}
