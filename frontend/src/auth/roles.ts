// Роли вложенные: viewer < operator < admin. Это только подсказка интерфейсу, какие кнопки показать:
// права по-настоящему проверяет сервер при каждом запросе.
export type Role = "viewer" | "operator" | "admin";

const RANK: Record<Role, number> = { viewer: 1, operator: 2, admin: 3 };

export const ROLE_LABELS: Record<Role, string> = {
  viewer: "наблюдатель",
  operator: "оператор",
  admin: "администратор",
};

function isRole(value: string): value is Role {
  return value in RANK;
}

/** Старшая из ролей пользователя или null, если известных ролей нет. */
export function highestRole(roles: readonly string[]): Role | null {
  let best: Role | null = null;
  for (const name of roles) {
    if (isRole(name) && (best === null || RANK[name] > RANK[best])) best = name;
  }
  return best;
}

/** Хватает ли пользователю роли `min` (старшая роль включает младшие). */
export function hasRole(roles: readonly string[], min: Role): boolean {
  const best = highestRole(roles);
  return best !== null && RANK[best] >= RANK[min];
}
