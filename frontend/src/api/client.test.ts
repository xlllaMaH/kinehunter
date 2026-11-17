import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ApiError, api, onUnauthorized, toApiError, unwrap } from "./client";
import { setCsrfToken } from "./csrf";

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });
}

describe("api client", () => {
  const fetchMock = vi.fn();

  beforeEach(() => {
    fetchMock.mockReset();
    vi.stubGlobal("fetch", fetchMock);
    setCsrfToken("tok-123");
  });

  afterEach(() => {
    onUnauthorized(null);
    setCsrfToken(null);
    vi.unstubAllGlobals();
  });

  function sentRequest(): Request {
    return fetchMock.mock.calls[0]![0] as Request;
  }

  it("добавляет X-CSRF-Token на изменяющих запросах", async () => {
    fetchMock.mockResolvedValue(jsonResponse({ id: "x" }));
    await api.POST("/api/jobs/{job_id}/pause", { params: { path: { job_id: 1 } } });
    expect(sentRequest().headers.get("X-CSRF-Token")).toBe("tok-123");
  });

  it("не добавляет X-CSRF-Token на чтении", async () => {
    fetchMock.mockResolvedValue(jsonResponse({}));
    await api.GET("/api/auth/me");
    expect(sentRequest().headers.get("X-CSRF-Token")).toBeNull();
  });

  it("при 401 вызывает обработчик конца сессии", async () => {
    const handler = vi.fn();
    onUnauthorized(handler);
    fetchMock.mockResolvedValue(jsonResponse({ code: "unauthorized", detail: "x" }, 401));
    await api.GET("/api/auth/me");
    expect(handler).toHaveBeenCalledTimes(1);
  });

  it("при 401 на самом входе обработчик не зовёт", async () => {
    const handler = vi.fn();
    onUnauthorized(handler);
    fetchMock.mockResolvedValue(jsonResponse({ code: "invalid_credentials", detail: "x" }, 401));
    await api.POST("/api/auth/login", { body: { username: "a", password: "b" } });
    expect(handler).not.toHaveBeenCalled();
  });

  it("unwrap выбрасывает ApiError с понятным текстом", async () => {
    fetchMock.mockResolvedValue(jsonResponse({ code: "invalid_credentials", detail: "wrong" }, 401));
    const call = unwrap(api.POST("/api/auth/login", { body: { username: "a", password: "b" } }));
    await expect(call).rejects.toMatchObject({ status: 401, code: "invalid_credentials" });
    await expect(call).rejects.toBeInstanceOf(ApiError);
  });
});

describe("toApiError", () => {
  it("разбирает 422 со списком полей", () => {
    const err = toApiError(422, { detail: [{ loc: ["body", "name"], msg: "Field required" }] });
    expect(err.message).toBe("name: Field required");
    expect(err.code).toBe("http_422");
  });

  it("для пустого тела даёт общий текст", () => {
    expect(toApiError(500, null).message).toBe("Ошибка 500");
  });
});
