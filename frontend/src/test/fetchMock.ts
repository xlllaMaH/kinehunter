import { vi } from "vitest";

export function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });
}

export function empty(status = 204): Response {
  return new Response(null, { status });
}

/** Подменяет fetch: обработчик получает Request и возвращает Response. Возвращает мок для проверок. */
export function mockFetch(handler: (request: Request) => Response | Promise<Response>) {
  const mock = vi.fn(async (request: Request) => handler(request));
  vi.stubGlobal("fetch", mock);
  return mock;
}

export function user(roles: string[], username = "tester") {
  return { id: 1, username, roles, csrf_token: "csrf-abc" };
}
