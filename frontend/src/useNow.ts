import { useEffect, useState } from "react";

/** Текущее время, обновляется раз в `everyMs`: для подписей вроде «5 с назад». */
export function useNow(everyMs = 1000): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const id = setInterval(() => setNow(Date.now()), everyMs);
    return () => clearInterval(id);
  }, [everyMs]);
  return now;
}
