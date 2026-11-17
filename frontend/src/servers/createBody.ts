import type { components } from "../api/schema";

export type ServerCreate = components["schemas"]["ServerCreateRequest"];

/** Поля формы «Добавить сервер». Числа хранятся строкой, пока человек печатает. */
export interface ServerFormValues {
  name: string;
  host: string;
  port: string;
  sshUser: string;
  authType: "key" | "password";
  password: string;
  privateKey: string;
  passphrase: string;
  threads: string;
  targetBaseUrl: string;
  allowedHosts: string;
  maxHeight: string;
  storageLimitMb: string;
  minFreeMb: string;
}

export const EMPTY_SERVER_FORM: ServerFormValues = {
  name: "",
  host: "",
  port: "22",
  sshUser: "",
  authType: "key",
  password: "",
  privateKey: "",
  passphrase: "",
  threads: "16",
  targetBaseUrl: "",
  allowedHosts: "",
  maxHeight: "",
  storageLimitMb: "",
  minFreeMb: "",
};

const NAME = /^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$/;
const HOST = /^[A-Za-z0-9]([A-Za-z0-9.:-]{0,253}[A-Za-z0-9])?$|^\[[0-9A-Fa-f:.]+\]$/;
const USER = /^[A-Za-z_][A-Za-z0-9_.-]{0,31}$/;
const INT = /^\d+$/;

function intIn(label: string, value: string, min: number, max: number): string | null {
  const t = value.trim();
  if (!INT.test(t) || Number(t) < min || Number(t) > max) return `${label}: целое число от ${min} до ${max}`;
  return null;
}

/** Мягкая проверка перед отправкой. Окончательно всё проверяет сервер и вернёт 422. */
export function validateServer(v: ServerFormValues): Record<string, string> {
  const errors: Record<string, string> = {};
  if (!NAME.test(v.name.trim())) errors.name = "Буквы, цифры, точка, дефис и подчёркивание (это имя агента)";
  if (!HOST.test(v.host.trim())) errors.host = "Имя в DNS или IP-адрес, без пробелов";
  const port = intIn("Порт", v.port, 1, 65535);
  if (port) errors.port = port;
  if (!USER.test(v.sshUser.trim())) errors.sshUser = "Имя пользователя для входа по SSH";
  const threads = intIn("Потоки", v.threads, 1, 1024);
  if (threads) errors.threads = threads;
  if (v.authType === "password" && v.password === "") errors.password = "Введите пароль";
  if (v.authType === "key" && v.privateKey.trim() === "")
    errors.privateKey = "Вставьте закрытый ключ или выберите файл";
  if (v.targetBaseUrl.trim() && !/^https?:\/\//.test(v.targetBaseUrl.trim())) {
    errors.targetBaseUrl = "Адрес начинается с http:// или https://";
  }
  for (const [key, label, min, max] of [
    ["maxHeight", "Высота кадра", 144, 4320],
    ["storageLimitMb", "Лимит места, МБ", 0, 100_000_000],
    ["minFreeMb", "Порог свободного места, МБ", 0, 100_000_000],
  ] as const) {
    if (v[key].trim()) {
      const problem = intIn(label, v[key], min, max);
      if (problem) errors[key] = problem;
    }
  }
  return errors;
}

/** Тело запроса. В настройки агента попадает только то, что заполнено. */
export function buildServerBody(v: ServerFormValues): ServerCreate {
  const settings: Record<string, string | number> = {};
  if (v.targetBaseUrl.trim()) settings.TARGET_BASE_URL = v.targetBaseUrl.trim();
  if (v.allowedHosts.trim()) settings.ALLOWED_TARGET_HOSTS = v.allowedHosts.trim();
  if (v.maxHeight.trim()) settings.DOWNLOAD_MAX_HEIGHT = Number(v.maxHeight);
  if (v.storageLimitMb.trim()) settings.STORAGE_LIMIT_MB = Number(v.storageLimitMb);
  if (v.minFreeMb.trim()) settings.MIN_FREE_SPACE_MB = Number(v.minFreeMb);
  const body: ServerCreate = {
    name: v.name.trim(),
    host: v.host.trim(),
    port: Number(v.port),
    ssh_user: v.sshUser.trim(),
    auth_type: v.authType,
    threads: Number(v.threads),
    agent_settings: settings,
  };
  if (v.authType === "password") {
    body.password = v.password;
  } else {
    body.private_key = v.privateKey;
    if (v.passphrase) body.passphrase = v.passphrase;
  }
  return body;
}
