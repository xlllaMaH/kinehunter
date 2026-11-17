import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { App } from "./App";
import { api } from "./api/client";
import { setCsrfToken } from "./api/csrf";
import { FakeEventSource } from "./test/fakeEventSource";
import { empty, json, mockFetch, user } from "./test/fetchMock";
import { renderWithProviders } from "./test/render";

beforeEach(() => FakeEventSource.install());

afterEach(() => {
  setCsrfToken(null);
  vi.unstubAllGlobals();
});

const path = (request: Request) => new URL(request.url).pathname;

describe("вход и роли", () => {
  it("без сессии показывает экран входа, а не приложение", async () => {
    mockFetch(() => json({ code: "not_authenticated", detail: "login required" }, 401));
    renderWithProviders(<App />);
    expect(await screen.findByRole("heading", { name: "Вход" })).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "Дашборд" })).not.toBeInTheDocument();
  });

  it("оператор не видит пункт «Аудит»", async () => {
    mockFetch(() => json(user(["operator"])));
    renderWithProviders(<App />);
    expect(await screen.findByRole("link", { name: "Задания" })).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "Аудит" })).not.toBeInTheDocument();
  });

  it("администратор видит пункт «Аудит»", async () => {
    mockFetch(() => json(user(["admin"])));
    renderWithProviders(<App />);
    expect(await screen.findByRole("link", { name: "Аудит" })).toBeInTheDocument();
  });

  it("неверный пароль: сообщение и очищенное поле пароля", async () => {
    mockFetch((req) =>
      path(req) === "/api/auth/login"
        ? json({ code: "invalid_credentials", detail: "wrong" }, 401)
        : json({ code: "not_authenticated", detail: "x" }, 401),
    );
    renderWithProviders(<App />);
    const ui = userEvent.setup();
    await ui.type(await screen.findByLabelText("Логин"), "admin");
    await ui.type(screen.getByLabelText("Пароль"), "bad");
    await ui.click(screen.getByRole("button", { name: "Войти" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Неверный логин или пароль");
    expect(screen.getByLabelText("Пароль")).toHaveValue("");
  });

  it("блокировка после серии неудач показывается человеческим текстом", async () => {
    mockFetch((req) =>
      path(req) === "/api/auth/login"
        ? json({ code: "too_many_attempts", detail: "later" }, 429)
        : json({ code: "not_authenticated", detail: "x" }, 401),
    );
    renderWithProviders(<App />);
    const ui = userEvent.setup();
    await ui.type(await screen.findByLabelText("Логин"), "admin");
    await ui.type(screen.getByLabelText("Пароль"), "bad");
    await ui.click(screen.getByRole("button", { name: "Войти" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Слишком много неудачных попыток");
  });

  it("успешный вход открывает приложение, выход присылает CSRF и возвращает на вход", async () => {
    let signedIn = false;
    const fetchMock = mockFetch((req) => {
      const p = path(req);
      if (p === "/api/auth/login") {
        signedIn = true;
        return json(user(["operator"]));
      }
      if (p === "/api/auth/logout") return empty();
      return signedIn
        ? json(user(["operator"]))
        : json({ code: "not_authenticated", detail: "x" }, 401);
    });
    renderWithProviders(<App />);
    const ui = userEvent.setup();
    await ui.type(await screen.findByLabelText("Логин"), "op");
    await ui.type(screen.getByLabelText("Пароль"), "secret-pass");
    await ui.click(screen.getByRole("button", { name: "Войти" }));
    expect(await screen.findByRole("link", { name: "Дашборд" })).toBeInTheDocument();
    expect(screen.getByText("tester")).toBeInTheDocument();

    await ui.click(screen.getByRole("button", { name: "Выйти" }));
    expect(await screen.findByRole("heading", { name: "Вход" })).toBeInTheDocument();
    const logout = fetchMock.mock.calls.map((c) => c[0]).find((r) => path(r) === "/api/auth/logout");
    expect(logout?.headers.get("X-CSRF-Token")).toBe("csrf-abc");
  });

  it("если сессия кончилась посреди работы, возвращает на экран входа", async () => {
    mockFetch((req) =>
      path(req) === "/api/auth/me"
        ? json(user(["operator"]))
        : json({ code: "not_authenticated", detail: "x" }, 401),
    );
    renderWithProviders(<App />);
    await screen.findByRole("link", { name: "Дашборд" });
    // любой запрос страницы, получивший 401, выводит на вход
    await api.GET("/api/jobs");
    await waitFor(() => expect(screen.getByRole("heading", { name: "Вход" })).toBeInTheDocument());
  });
});
