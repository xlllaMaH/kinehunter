// Какие кнопки управления показать у задания в каждом статусе. Это подсказка по таблице
// переходов сервера (coordinator/domain/states.py): последнее слово всё равно за сервером.

export type JobAction = "start" | "resume" | "pause" | "stop";

export interface ActionView {
  action: JobAction;
  label: string;
  /** Опасное действие: перед ним спрашиваем подтверждение. */
  confirm?: boolean;
}

const START: ActionView = { action: "start", label: "Запустить" };
const RESUME: ActionView = { action: "resume", label: "Продолжить" };
const PAUSE: ActionView = { action: "pause", label: "Пауза" };
const STOP: ActionView = { action: "stop", label: "Стоп", confirm: true };

const BY_STATUS: Record<string, ActionView[]> = {
  created: [START],
  running: [PAUSE, STOP],
  pausing: [RESUME, STOP],
  paused: [RESUME, STOP],
  stopped: [RESUME],
};

export function actionsFor(status: string): ActionView[] {
  return BY_STATUS[status] ?? [];
}

export const ACTION_DONE: Record<JobAction, string> = {
  start: "Задание запущено",
  resume: "Задание возобновлено",
  pause: "Пауза запрошена, блоки в работе дойдут до конца",
  stop: "Остановка запрошена",
};

// Удалять можно только то, над чем никто не работает (так же решает и сервер, который вернёт 409)
const DELETABLE = new Set(["created", "stopped", "completed", "failed"]);

export function canDelete(status: string): boolean {
  return DELETABLE.has(status);
}
