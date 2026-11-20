import type { ReactNode } from "react";

import { useAuth } from "./AuthContext";
import type { Role } from "./roles";

/** Показывает содержимое только пользователям с ролью не ниже `min`. Это лишь скрытие кнопок:
 * сервер проверяет права сам и вернёт 403, даже если кнопку как-то показали. */
export function Can({ min, children }: { min: Role; children: ReactNode }) {
  const { can } = useAuth();
  return can(min) ? <>{children}</> : null;
}
