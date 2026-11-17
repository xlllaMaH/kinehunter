// Цвет точки и полоски у карточки агента: зелёный только у живого, иначе нейтральный или красный
export const ACCENT: Record<string, string> = {
  online: "var(--mantine-color-green-6)",
  offline: "var(--mantine-color-red-6)",
  disabled: "var(--mantine-color-gray-5)",
};

export function accentFor(status: string): string {
  return ACCENT[status] ?? ACCENT["offline"]!;
}
