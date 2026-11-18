// Русские подписи и цвета статусов. Значения совпадают со статусами сервера (shared/statuses.py).

export interface StatusView {
  label: string;
  color: string;
}

const UNKNOWN: StatusView = { label: "неизвестно", color: "gray" };

export const JOB_STATUS: Record<string, StatusView> = {
  created: { label: "создано", color: "gray" },
  validating: { label: "проверка", color: "cyan" },
  running: { label: "идёт", color: "green" },
  pausing: { label: "ставится на паузу", color: "yellow" },
  paused: { label: "на паузе", color: "yellow" },
  stopping: { label: "останавливается", color: "orange" },
  stopped: { label: "остановлено", color: "gray" },
  completed: { label: "завершено", color: "blue" },
  failed: { label: "ошибка", color: "red" },
};

export const WORKER_STATUS: Record<string, StatusView> = {
  online: { label: "онлайн", color: "green" },
  offline: { label: "нет связи", color: "red" },
  disabled: { label: "отключён", color: "gray" },
};

export const SERVER_STATUS: Record<string, StatusView> = {
  new: { label: "добавлен", color: "gray" },
  checked: { label: "проверен", color: "cyan" },
  deploying: { label: "идёт установка", color: "blue" },
  deployed: { label: "агент установлен", color: "green" },
  failed: { label: "ошибка", color: "red" },
};

export const ITEM_STATUS: Record<string, StatusView> = {
  pending: { label: "ждёт проверки", color: "gray" },
  checking: { label: "проверяется", color: "cyan" },
  not_found: { label: "не найдено", color: "gray" },
  found: { label: "найдено", color: "teal" },
  download_queued: { label: "в очереди на скачивание", color: "indigo" },
  downloading: { label: "скачивается", color: "blue" },
  completed: { label: "скачано", color: "green" },
  skipped: { label: "пропущено", color: "gray" },
  forbidden: { label: "закрыто (403)", color: "orange" },
  rate_limited: { label: "лимит запросов", color: "yellow" },
  retry_wait: { label: "ждёт повтора", color: "yellow" },
  failed: { label: "ошибка", color: "red" },
  cancelled: { label: "отменено", color: "gray" },
};

export const CHUNK_STATUS: Record<string, StatusView> = {
  pending: { label: "свободны", color: "gray" },
  leased: { label: "в работе", color: "blue" },
  done: { label: "готовы", color: "green" },
  failed: { label: "с ошибкой", color: "red" },
};

export function view(table: Record<string, StatusView>, status: string): StatusView {
  return table[status] ?? { ...UNKNOWN, label: status };
}
