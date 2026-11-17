// CSRF-токен живёт только в памяти страницы. Источник: ответы /api/auth/login и /api/auth/me.
// В localStorage его не пишем: он нужен лишь на время сессии и приходит заново при каждой загрузке.
let token: string | null = null;

export function setCsrfToken(value: string | null): void {
  token = value;
}

export function getCsrfToken(): string | null {
  return token;
}
