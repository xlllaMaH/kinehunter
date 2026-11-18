import createClient, { type Middleware } from "openapi-fetch";

import { getCsrfToken } from "./csrf";
import type { paths } from "./schema";

const SAFE_METHODS = new Set(["GET", "HEAD", "OPTIONS"]);

/** Ошибка API в одном виде: статус, машинный код сервера и текст для человека. */
export class ApiError extends Error {
  constructor(
    readonly status: number,
    readonly code: string,
    message: string,
  ) {
    super(message);
    this.name = "ApiError";
  }
}

// Страница входа регистрирует здесь обработчик «сессия кончилась» (401 на любом запросе, кроме входа).
let unauthorizedHandler: (() => void) | null = null;

export function onUnauthorized(handler: (() => void) | null): void {
  unauthorizedHandler = handler;
}

const csrfAndSession: Middleware = {
  onRequest({ request }) {
    const csrf = getCsrfToken();
    if (csrf && !SAFE_METHODS.has(request.method.toUpperCase())) {
      request.headers.set("X-CSRF-Token", csrf);
    }
    return request;
  },
  onResponse({ request, response }) {
    const isLogin = new URL(request.url).pathname === "/api/auth/login";
    if (response.status === 401 && !isLogin) unauthorizedHandler?.();
    return response;
  },
};

// Адрес берём у самой страницы: и в проде, и в dev (прокси Vite) браузер видит один origin,
// поэтому cookie уходят сами, а CORS не нужен.
// fetch берём в момент вызова, а не при создании клиента: так его можно подменить в тестах.
export const api = createClient<paths>({
  baseUrl: globalThis.location.origin,
  fetch: (request) => globalThis.fetch(request),
});
api.use(csrfAndSession);

const REASONS: Record<string, string> = {
  invalid_credentials: "Неверный логин или пароль",
  too_many_attempts: "Слишком много неудачных попыток входа, подождите несколько минут",
  forbidden: "Недостаточно прав для этого действия",
  csrf_failed: "Сессия устарела, обновите страницу",
  not_authenticated: "Нужно войти",
  job_not_found: "Задание не найдено",
  worker_not_found: "Агент не найден",
  invalid_transition: "Сейчас это действие недоступно",
  job_state_conflict: "Состояние задания не позволяет это изменить",
  invalid_job: "Проверьте значения",
  invalid_worker: "Проверьте значения",
  too_many_streams: "Слишком много открытых окон с живыми данными",
  credentials_disabled: "Страница серверов выключена: в .env координатора не задан CREDENTIALS_KEY",
  server_not_found: "Сервер не найден",
  name_taken: "Сервер с таким именем уже есть",
  agent_name_in_use: "Агент с таким именем сейчас работает: выберите другое имя",
  bad_key: "Закрытый ключ не читается: неверный формат или не хватает парольной фразы",
  host_key_unconfirmed: "Сначала подтвердите отпечаток сервера",
  nothing_to_confirm: "Нечего подтверждать: сначала проверьте сервер",
  fingerprint_changed: "Отпечаток сервера изменился: проверьте сервер ещё раз",
  deploy_in_progress: "На этом сервере уже идёт установка",
  artifact_missing: "В образе координатора нет пакета агента",
  ca_missing: "У координатора нет сертификата для агентов",
  enrollment_disabled: "У координатора не задан AGENT_ENROLLMENT_KEY",
  invalid_agent_settings: "Недопустимая настройка агента",
  storage_error: "Хранилище видео не ответило: ничего не удалено, попробуйте позже",
  storage_disabled: "Хранилище видео не настроено на сервере",
  media_not_found: "Такого видео в хранилище нет",
  credentials_unreadable: "Сохранённый доступ не расшифровывается: сменился CREDENTIALS_KEY",
};

// Для этих кодов к русскому пояснению добавляем точный текст сервера: в нём причина
// (например, «last worker cannot be removed» или «threads must be between 1 and 1024»).
const SHOW_SERVER_DETAIL = new Set([
  "invalid_transition",
  "job_state_conflict",
  "invalid_job",
  "invalid_worker",
  "invalid_agent_settings",
]);

/** Разбор тела ошибки: `{code, detail}` или 422 со списком `detail: [{loc, msg}]`. */
export function toApiError(status: number, body: unknown): ApiError {
  const obj = (body ?? {}) as { code?: unknown; detail?: unknown };
  const code = typeof obj.code === "string" ? obj.code : `http_${status}`;
  let detail: string;
  if (typeof obj.detail === "string") {
    detail = obj.detail;
  } else if (Array.isArray(obj.detail)) {
    detail = obj.detail
      .map((e: { loc?: unknown[]; msg?: string }) => `${(e.loc ?? []).slice(1).join(".")}: ${e.msg ?? ""}`)
      .join("; ");
  } else {
    detail = `Ошибка ${status}`;
  }
  const reason = REASONS[code];
  const message = reason ? (SHOW_SERVER_DETAIL.has(code) ? `${reason}: ${detail}` : reason) : detail;
  return new ApiError(status, code, message);
}

interface Result<T> {
  data?: T;
  error?: unknown;
  response: Response;
}

/** Как `unwrap`, но отдаёт и сам ответ: нужны заголовки (например, число удалённых видео). */
export async function unwrapResponse<T>(
  call: Promise<Result<T>>,
): Promise<{ data: T; response: Response }> {
  const { data, error, response } = await call;
  if (!response.ok) throw toApiError(response.status, error);
  return { data: data as T, response };
}

/** Превращает ответ openapi-fetch в значение или ApiError: удобно для useQuery и useMutation. */
export async function unwrap<T>(call: Promise<Result<T>>): Promise<T> {
  const { data, error, response } = await call;
  if (!response.ok) throw toApiError(response.status, error);
  return data as T;
}
