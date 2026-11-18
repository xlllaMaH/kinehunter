import type { IconName } from "./layout/icons";

// Пункты меню слева, по группам. Аудит видит только admin (скрытие по роли, права проверяет сервер).
export interface NavItem {
  path: string;
  label: string;
  icon: IconName;
  adminOnly?: boolean;
}

export interface NavGroup {
  /** Подпись группы (в свёрнутой панели не видна). */
  label: string;
  items: NavItem[];
}

export const NAV_GROUPS: NavGroup[] = [
  {
    label: "Управление",
    items: [
      { path: "/", label: "Дашборд", icon: "dashboard" },
      { path: "/jobs", label: "Задания", icon: "jobs" },
      { path: "/workers", label: "Агенты", icon: "agents" },
      { path: "/downloads", label: "Загрузки", icon: "downloads" },
      { path: "/servers", label: "Серверы", icon: "servers", adminOnly: true },
      { path: "/terminal", label: "Терминал", icon: "terminal", adminOnly: true },
    ],
  },
  {
    label: "Журналы",
    items: [
      { path: "/results", label: "Результаты", icon: "results" },
      { path: "/events", label: "События", icon: "events" },
      { path: "/audit", label: "Аудит", icon: "audit", adminOnly: true },
    ],
  },
];

/** Пункт подсвечен на своей странице и на вложенных (/jobs/5 подсвечивает «Задания»). */
export function isActivePath(itemPath: string, current: string): boolean {
  if (itemPath === "/") return current === "/";
  return current === itemPath || current.startsWith(`${itemPath}/`);
}
