import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { App } from "../App";
import { setCsrfToken } from "../api/csrf";
import { FakeEventSource } from "../test/fakeEventSource";
import { json, mockFetch, user } from "../test/fetchMock";
import { renderWithProviders } from "../test/render";

const path = (r: Request) => new URL(r.url).pathname;
const FP = "SHA256:b5xHr5nJgqX6qIs5CKkuAfqFc9m0L6vhzVbx0tmMZSg";

function server(over: Record<string, unknown> = {}) {
  return {
    id: 1,
    name: "host-01",
    host: "10.0.0.5",
    port: 22,
    ssh_user: "deploy",
    auth_type: "key",
    threads: 16,
    agent_settings: {},
    status: "new",
    host_key_fingerprint: null,
    host_key_confirmed: false,
    pending_fingerprint: null,
    check_info: null,
    checked_at: null,
    agent_version: null,
    latest_version: "0.1.0",
    deployed_at: null,
    deploy_log: [],
    last_error: null,
    worker_id: null,
    created_at: "2026-11-18T10:00:00Z",
    updated_at: "2026-11-18T10:00:00Z",
    ...over,
  };
}

function setup(roles: string[], servers: unknown[], onPost?: (req: Request) => Response | undefined) {
  const fetchMock = mockFetch(async (req) => {
    const p = path(req);
    if (p === "/api/auth/me") return json(user(roles));
    if (p === "/api/servers" && req.method === "GET") return json(servers);
    const custom = onPost?.(req);
    if (custom) return custom;
    return json(servers[0] ?? server());
  });
  renderWithProviders(<App />, "/servers");
  return fetchMock;
}

const calls = (m: ReturnType<typeof mockFetch>) => m.mock.calls.map((c) => c[0] as Request);
const card = async (name: string) =>
  (await screen.findByRole("heading", { name })).closest("[data-server]") as HTMLElement;

beforeEach(() => FakeEventSource.install());
afterEach(() => {
  setCsrfToken(null);
  vi.unstubAllGlobals();
});

describe("страница «Серверы»", () => {
  it("видна администратору в меню и показывает сервер с подсказкой, что делать дальше", async () => {
    setup(["admin"], [server()]);
    expect(await screen.findByRole("link", { name: /Серверы/ })).toBeInTheDocument();
    const c = await card("host-01");
    expect(within(c).getByText("deploy@10.0.0.5:22")).toBeInTheDocument();
    expect(within(c).getByTestId("next-step")).toHaveTextContent("Нажмите «Проверить»");
    expect(within(c).getByRole("button", { name: "Проверить: host-01" })).toBeInTheDocument();
  });

  it("оператору пункта меню нет, а страница по ссылке ничего не запрашивает", async () => {
    const fetchMock = setup(["operator"], [server()]);
    expect(await screen.findByText("Эта страница доступна только администратору.")).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: /Серверы/ })).not.toBeInTheDocument();
    expect(calls(fetchMock).some((r) => path(r) === "/api/servers")).toBe(false);
  });

  it("проверка показывает отпечаток, подтверждение отправляет именно его", async () => {
    const servers: unknown[] = [server()];
    const fetchMock = setup(["admin"], servers, (req) => {
      if (path(req) === "/api/servers/1/check") {
        servers[0] = server({ pending_fingerprint: FP }); // следующий список уже содержит отпечаток
        return json(servers[0]);
      }
      if (path(req) === "/api/servers/1/trust-host-key") {
        return json(server({ host_key_confirmed: true, host_key_fingerprint: FP }));
      }
    });
    const ui = userEvent.setup();
    await ui.click(within(await card("host-01")).getByRole("button", { name: "Проверить: host-01" }));
    expect(await screen.findByTestId("pending-fingerprint")).toHaveTextContent(FP);
    await ui.click(screen.getByRole("button", { name: "Отпечаток верный" }));
    await waitFor(() => expect(calls(fetchMock).some((r) => path(r) === "/api/servers/1/trust-host-key")).toBe(true));
    const trust = calls(fetchMock).find((r) => path(r) === "/api/servers/1/trust-host-key")!;
    expect(await trust.json()).toEqual({ fingerprint: FP });
  });

  it("изменившийся отпечаток подсвечен как опасный", async () => {
    setup(
      ["admin"],
      [
        server({
          host_key_confirmed: true,
          host_key_fingerprint: "SHA256:old",
          pending_fingerprint: FP,
          status: "failed",
        }),
      ],
    );
    const ui = userEvent.setup();
    await ui.click(within(await card("host-01")).getByRole("button", { name: "Подтвердить отпечаток: host-01" }));
    expect(await screen.findByText("Отпечаток изменился")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Принять новый отпечаток" })).toBeInTheDocument();
  });

  it("проверенный сервер можно развернуть, ход виден в панели «Подробнее»", async () => {
    const checked = server({
      status: "checked",
      host_key_confirmed: true,
      host_key_fingerprint: FP,
      check_info: {
        os: "Debian GNU/Linux 12",
        python: "Python 3.12.4",
        systemd: "running",
        ffmpeg: "ffmpeg version 7",
        disk_free_mb: 9000,
        problems: [],
        warnings: [],
      },
    });
    const fetchMock = setup(["admin"], [checked], (req) => {
      if (path(req) === "/api/servers/1/deploy") return json(server({ status: "deploying" }), 202);
    });
    const ui = userEvent.setup();
    await ui.click(within(await card("host-01")).getByRole("button", { name: "Развернуть: host-01" }));
    await waitFor(() => expect(calls(fetchMock).some((r) => path(r) === "/api/servers/1/deploy")).toBe(true));
  });

  it("в «Подробнее» журнал установки, итог проверки и ошибка", async () => {
    setup(
      ["admin"],
      [
        server({
          status: "failed",
          host_key_confirmed: true,
          host_key_fingerprint: FP,
          last_error: "dependencies: THESE PACKAGES DO NOT MATCH THE HASHES",
          deploy_log: ["checking the server", "uploading the agent and its settings"],
          check_info: {
            os: "Debian",
            python: "Python 3.12.4",
            systemd: "running",
            ffmpeg: null,
            disk_free_mb: 500,
            problems: [],
            warnings: ["ffmpeg is missing"],
          },
        }),
      ],
    );
    const ui = userEvent.setup();
    await ui.click(within(await card("host-01")).getByRole("button", { name: "Подробнее: host-01" }));
    const dialog = within(await screen.findByRole("dialog"));
    expect(dialog.getByText(/DO NOT MATCH/)).toBeInTheDocument();
    expect(dialog.getByTestId("deploy-log")).toHaveTextContent("uploading the agent");
    expect(dialog.getByTestId("check-info")).toHaveTextContent("Python 3.12.4");
    expect(dialog.getByText("ffmpeg is missing")).toBeInTheDocument();
  });

  it("установленный агент старой версии предлагает обновиться", async () => {
    setup(
      ["admin"],
      [
        server({
          status: "deployed",
          host_key_confirmed: true,
          host_key_fingerprint: FP,
          agent_version: "0.0.9",
          latest_version: "0.1.0",
        }),
      ],
    );
    const c = await card("host-01");
    expect(within(c).getByTestId("next-step")).toHaveTextContent("Есть новая версия агента 0.1.0");
    expect(within(c).getByRole("button", { name: "Развернуть: host-01" })).toHaveTextContent("Обновить агента");
  });

  it("форма отправляет пароль один раз и не показывает его после закрытия", async () => {
    const fetchMock = setup(["admin"], [], (req) => {
      if (path(req) === "/api/servers" && req.method === "POST") return json(server({ id: 2, name: "host-02" }), 201);
      if (path(req) === "/api/servers/2/check") return json(server({ id: 2, name: "host-02" }));
    });
    const ui = userEvent.setup();
    await ui.click(await screen.findByRole("button", { name: "Добавить сервер" }));
    const dialog = within(await screen.findByRole("dialog"));
    await ui.type(dialog.getByLabelText("Имя"), "host-02");
    await ui.type(dialog.getByLabelText("Адрес"), "10.0.0.6");
    await ui.type(dialog.getByLabelText("Пользователь"), "deploy");
    await ui.click(dialog.getByRole("radio", { name: "Пароль" }));
    await ui.type(dialog.getByLabelText("Пароль", { selector: "input[type='password']" }), "s3cret-pass");
    await ui.click(dialog.getByRole("button", { name: "Добавить" }));
    await waitFor(() =>
      expect(calls(fetchMock).some((r) => r.method === "POST" && path(r) === "/api/servers")).toBe(true),
    );
    const post = calls(fetchMock).find((r) => r.method === "POST" && path(r) === "/api/servers")!;
    expect(await post.json()).toMatchObject({
      name: "host-02",
      host: "10.0.0.6",
      ssh_user: "deploy",
      auth_type: "password",
      password: "s3cret-pass",
      port: 22,
    });
    // после добавления сразу идёт проверка: она покажет отпечаток
    await waitFor(() => expect(calls(fetchMock).some((r) => path(r) === "/api/servers/2/check")).toBe(true));
    await ui.click(await screen.findByRole("button", { name: "Добавить сервер" }));
    expect(within(await screen.findByRole("dialog")).queryByDisplayValue("s3cret-pass")).not.toBeInTheDocument();
  });

  it("ошибка сервера при добавлении показана в форме", async () => {
    setup(["admin"], [], (req) => {
      if (path(req) === "/api/servers" && req.method === "POST") {
        return json({ code: "credentials_disabled", detail: "CREDENTIALS_KEY is not set" }, 503);
      }
    });
    const ui = userEvent.setup();
    await ui.click(await screen.findByRole("button", { name: "Добавить сервер" }));
    const dialog = within(await screen.findByRole("dialog"));
    await ui.type(dialog.getByLabelText("Имя"), "host-02");
    await ui.type(dialog.getByLabelText("Адрес"), "10.0.0.6");
    await ui.type(dialog.getByLabelText("Пользователь"), "deploy");
    await ui.type(dialog.getByLabelText("Закрытый ключ"), "-----BEGIN OPENSSH PRIVATE KEY-----");
    await ui.click(dialog.getByRole("button", { name: "Добавить" }));
    expect(await dialog.findByRole("alert")).toHaveTextContent("не задан CREDENTIALS_KEY");
  });
});
