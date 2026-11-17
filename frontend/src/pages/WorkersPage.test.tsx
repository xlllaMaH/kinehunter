import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { App } from "../App";
import { setCsrfToken } from "../api/csrf";
import { FakeEventSource, sampleSnapshot } from "../test/fakeEventSource";
import { json, mockFetch, user } from "../test/fetchMock";
import { renderWithProviders } from "../test/render";

const path = (r: Request) => new URL(r.url).pathname;
const GB = 1024 ** 3;

function liveWorker(over: Record<string, unknown> = {}) {
  return {
    id: 1,
    name: "worker-01",
    status: "online",
    threads: 16,
    last_heartbeat: new Date(Date.now() - 4000).toISOString(),
    disk_free: 50 * GB,
    resources: {
      cpu_percent: 37.5,
      load_avg: [0.5, 0.4, 0.3],
      memory_used: 2 * GB,
      memory_total: 8 * GB,
      disk_used: 10 * GB,
      disk_total: 60 * GB,
      disk_free: 50 * GB,
    },
    downloads: 2,
    leased_chunks: 3,
    ...over,
  };
}

function setup(roles: string[], workers = [liveWorker(), liveWorker({ id: 2, name: "worker-02", threads: 32 })]) {
  const fetchMock = mockFetch((req) => {
    const p = path(req);
    if (p === "/api/auth/me") return json(user(roles));
    if (p === "/api/workers") {
      return json(workers.map((w) => ({ id: w.id, name: w.name, version: "0.6.0", status: w.status, last_heartbeat: null, threads: w.threads, disk_free: 1, live: null })));
    }
    if (p === "/api/workers/1/rotate-token") return json({ rotated: true, grace_s: 12 });
    return json({ id: 1, name: "worker-01", version: "0.6.0", status: "online", last_heartbeat: null, threads: 16, disk_free: 1, live: null });
  });
  renderWithProviders(<App />, "/workers");
  return fetchMock;
}

async function showWorkers(workers: unknown[]) {
  await screen.findByRole("heading", { name: "Агенты", level: 2 });
  await vi.waitFor(() => expect(FakeEventSource.instances.length).toBeGreaterThan(0));
  act(() => FakeEventSource.last.emit("snapshot", sampleSnapshot({ workers })));
}

const calls = (m: ReturnType<typeof mockFetch>) => m.mock.calls.map((c) => c[0] as Request);

beforeEach(() => FakeEventSource.install());
afterEach(() => {
  setCsrfToken(null);
  vi.unstubAllGlobals();
});

describe("агенты", () => {
  it("карточка: статус, heartbeat, блоки, загрузки, ресурсы и версия", async () => {
    setup(["viewer"]);
    await showWorkers([liveWorker(), liveWorker({ id: 2, name: "worker-02", threads: 32 })]);
    const card = (await screen.findByRole("heading", { name: "worker-01" })).closest("[data-worker]") as HTMLElement;
    expect(within(card).getByText("онлайн")).toBeInTheDocument();
    expect(within(card).getByTestId("heartbeat")).toHaveTextContent(/Heartbeat: \d+ с назад/);
    expect(within(card).getByText("37,5%")).toBeInTheDocument();
    expect(within(card).getByText("2 ГБ из 8 ГБ")).toBeInTheDocument();
    expect(within(card).getByText(/занято 10 ГБ из 60 ГБ/)).toBeInTheDocument();
    expect(await within(card).findByText("v0.6.0")).toBeInTheDocument();
    expect(document.querySelectorAll("[data-worker]")).toHaveLength(2);
  });

  it("наблюдатель не видит кнопок управления", async () => {
    setup(["viewer"]);
    await showWorkers([liveWorker()]);
    await screen.findByRole("heading", { name: "worker-01" });
    expect(screen.queryByRole("button", { name: "Отключить" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Применить" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Сменить токен" })).not.toBeInTheDocument();
  });

  it("оператор меняет потоки и отключает агента, но токен менять не может", async () => {
    const fetchMock = setup(["operator"]);
    await showWorkers([liveWorker()]);
    const ui = userEvent.setup();
    const threads = await screen.findByLabelText("Потоки");
    await ui.clear(threads);
    await ui.type(threads, "24");
    await ui.click(screen.getByRole("button", { name: "Применить" }));
    await waitFor(() => expect(calls(fetchMock).some((r) => r.method === "PATCH")).toBe(true));
    const patch = calls(fetchMock).find((r) => r.method === "PATCH")!;
    expect(path(patch)).toBe("/api/workers/1");
    expect(patch.headers.get("X-CSRF-Token")).toBe("csrf-abc");
    expect(await patch.clone().json()).toEqual({ threads: 24 });

    await ui.click(screen.getByRole("button", { name: "Отключить" }));
    await waitFor(() => expect(calls(fetchMock).filter((r) => r.method === "PATCH")).toHaveLength(2));
    expect(await calls(fetchMock).filter((r) => r.method === "PATCH")[1]!.clone().json()).toEqual({ enabled: false });
    expect(screen.queryByRole("button", { name: "Сменить токен" })).not.toBeInTheDocument();
  });

  it("у отключённого агента кнопка «Включить»", async () => {
    setup(["operator"]);
    await showWorkers([liveWorker({ status: "disabled" })]);
    expect(await screen.findByRole("button", { name: "Включить" })).toBeInTheDocument();
  });

  it("не даёт отправить плохое число потоков", async () => {
    const fetchMock = setup(["operator"]);
    await showWorkers([liveWorker()]);
    const ui = userEvent.setup();
    const threads = await screen.findByLabelText("Потоки");
    await ui.clear(threads);
    await ui.type(threads, "0");
    expect(screen.getByRole("button", { name: "Применить" })).toBeDisabled();
    expect(calls(fetchMock).some((r) => r.method === "PATCH")).toBe(false);
  });

  it("администратор меняет токен после подтверждения, токен в ответе не нужен", async () => {
    const fetchMock = setup(["admin"]);
    await showWorkers([liveWorker()]);
    const ui = userEvent.setup();
    await ui.click(await screen.findByRole("button", { name: "Сменить токен" }));
    const dialog = await screen.findByRole("dialog");
    expect(calls(fetchMock).some((r) => path(r).endsWith("/rotate-token"))).toBe(false);
    await ui.click(within(dialog).getByRole("button", { name: "Сменить" }));
    await waitFor(() => expect(calls(fetchMock).some((r) => path(r) === "/api/workers/1/rotate-token")).toBe(true));
    const req = calls(fetchMock).find((r) => path(r).endsWith("/rotate-token"))!;
    expect(req.method).toBe("POST");
    expect(req.headers.get("X-CSRF-Token")).toBe("csrf-abc");
  });

  it("без данных от потока ждёт, а не падает", async () => {
    setup(["viewer"]);
    expect(await screen.findByText("Ждём первые данные…")).toBeInTheDocument();
  });
});
