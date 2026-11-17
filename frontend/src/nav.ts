// Пункты меню слева. Аудит видит только admin (скрытие по роли добавится в 7.03).
export interface NavItem {
  path: string;
  label: string;
  adminOnly?: boolean;
}

export const NAV_ITEMS: NavItem[] = [
  { path: "/", label: "Дашборд" },
  { path: "/jobs", label: "Задания" },
  { path: "/workers", label: "Агенты" },
  { path: "/results", label: "Результаты" },
  { path: "/events", label: "События" },
  { path: "/audit", label: "Аудит", adminOnly: true },
];
