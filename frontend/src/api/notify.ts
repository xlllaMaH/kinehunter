import { notifications } from "@mantine/notifications";

import { ApiError } from "./client";

export function errorMessage(error: unknown): string {
  return error instanceof ApiError ? error.message : "Нет связи с сервером";
}

export function showError(error: unknown, title = "Не получилось"): void {
  notifications.show({ color: "red", title, message: errorMessage(error) });
}

export function showSuccess(message: string): void {
  notifications.show({ color: "green", message });
}
