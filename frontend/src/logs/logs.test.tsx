import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { App } from "../App";
import { setCsrfToken } from "../api/csrf";
import { FakeEventSource } from "../test/fakeEventSource";
import { json, mockFetch, user } from "../test/fetchMock";
import { renderWithProviders } from "../test/render";

const path = (r: Request) => new URL(r.url).pathname;

const JOB = {
  id: 7, name: "Прогон", range_start: 0, range_end: 999, status: "running", chunk_size: 100, limits: {},
  workers: [], started_at: null, finished_at: null, created_at: "2026-11-17T10:00:00Z", updated_at: "2026-11-17T10:00:00Z",
  progress: { ids_total: 1000, ids_processed: 10, percent: 1, chunks: {}, items: {} },
};

const WORKERS = [
  { id: 1, name: "worker-01", version: "1", status: "online", last_heartbeat: null, threads: 16, disk_free: 1, live: null },
  { id: 2, name: "worker-02", version: "1", status: "online", last_heartbeat: null, threads: 32, disk_free: 1, live: null },
];

const event = (id: number, over: Record<string, unknown> = {}) => ({
  id, ts: "2026-11-17T10:00:00Z", level: "info", result: "success", operation: "chunk.complete",
  job_id: 7, worker_id: 2, chunk_id: 4, external_id: null, error_code: null, message: `сообщение ${id}`, details: null, ...over,
});

const audit = (id: number, over: Record<string, unknown> = {}) => ({
  id, ts: "2026-11-17T10:00:00Z", user_id: 1, username: "admin", action: "job.stop", target_type: "job", target_id: "7",
  result: "success", ip: "172.18.0.1", details: null, ...over,
});

function setup(roles: string[], opts: { events?: unknown[]; audits?: unknown[] } = {}) {
  const events = opts.events ?? [
    event(1),
    event(2, { level: "error", result: "failure", operation: "chunk_failed", error_code: "boom", details: { attempt: 3 } }),
  ];
  const audits = opts.audits ?? [audit(1), audit(2, { result: "denied", action: "job.create", username: "viewer", details: { reason: "role" } })];
  return mockFetch(async (req) => {
    const p = path(req);
    if (p === "/api/auth/me") return json(user(roles));
    if (p === "/api/workers") return json(WORKERS);
    if (p === "/api/jobs") return json({ items: [JOB], total: 1, limit: 20, offset: 0 });
    if (p === "/api/jobs/7") return json(JOB);
    if (p === "/api/jobs/7/events") return json({ items: events, total: events.length, limit: 50, offset: 0 });
    if (p === "/api/audit") return json({ items: audits, total: audits.length, limit: 50, offset: 0 });
    return json({}, 404);
  });
}

const calls = (m: ReturnType<typeof mockFetch>) => m.mock.calls.map((c) => c[0] as Request);
const forPath = (m: ReturnType<typeof mockFetch>, p: string) => calls(m).filter((r) => path(r) === p);

beforeEach(() => FakeEventSource.install());
afterEach(() => {
  setCsrfToken(null);
  vi.unstubAllGlobals();
});

describe("события", () => {
  it("вкладка задания показывает записи, имя агента и сообщение", async () => {
    setup(["viewer"]);
    renderWithProviders(<App />, "/jobs/7?tab=events");
    expect((await screen.findAllByText("сообщение 1")).length).toBeGreaterThan(0);
    expect(screen.getAllByText("boom: сообщение 2").length).toBeGreaterThan(0);
    expect(screen.getAllByText(/worker-02/).length).toBeGreaterThan(0);
    expect(screen.getByTestId("log-total")).toHaveTextContent("Записей: 2");
  });

  it("детали записи свёрнуты и раскрываются по нажатию", async () => {
    setup(["viewer"]);
    renderWithProviders(<App />, "/jobs/7?tab=events");
    await screen.findAllByText("сообщение 1");
    expect(screen.queryByText(/"attempt": 3/)).not.toBeInTheDocument();
    await userEvent.setup().click(screen.getAllByText("детали")[0]!);
    expect(await screen.findByText(/"attempt": 3/)).toBeInTheDocument();
  });

  it("фильтры уходят в запрос с задержкой: операция и id (агент и уровень проверены в queryBuild)", async () => {
    const fetchMock = setup(["viewer"]);
    renderWithProviders(<App />, "/jobs/7?tab=events");
    await screen.findAllByText("сообщение 1");
    const ui = userEvent.setup();
    await ui.type(screen.getByLabelText("Операция"), "chunk_failed");
    await ui.type(screen.getByLabelText("id"), "12");
    await waitFor(
      () => {
        const q = new URL(forPath(fetchMock, "/api/jobs/7/events").at(-1)!.url).searchParams;
        expect(q.get("operation")).toBe("chunk_failed");
        expect(q.get("external_id")).toBe("12");
        expect(q.get("offset")).toBe("0");
      },
      { timeout: 3000 },
    );
  });

  it("два быстрых изменения подряд (очистка операции и ввод id) оба доходят до запроса", async () => {
    const fetchMock = setup(["viewer"]);
    renderWithProviders(<App />, "/jobs/7?tab=events");
    await screen.findAllByText("сообщение 1");
    const operation = screen.getByLabelText("Операция");
    fireEvent.change(operation, { target: { value: "chunk_failed" } });
    await waitFor(() => expect(new URL(forPath(fetchMock, "/api/jobs/7/events").at(-1)!.url).searchParams.get("operation")).toBe("chunk_failed"), { timeout: 3000 });
    fireEvent.change(operation, { target: { value: "" } });
    fireEvent.change(screen.getByLabelText("id"), { target: { value: "16" } });
    await waitFor(
      () => {
        const q = new URL(forPath(fetchMock, "/api/jobs/7/events").at(-1)!.url).searchParams;
        expect(q.get("external_id")).toBe("16");
        expect(q.has("operation")).toBe(false);
      },
      { timeout: 3000 },
    );
  });

  it("страница «События» берёт идущее задание и пустой ответ объясняет словами", async () => {
    setup(["viewer"], { events: [] });
    renderWithProviders(<App />, "/events");
    expect(await screen.findByText("Подходящих событий нет.")).toBeInTheDocument();
    expect(screen.getByDisplayValue("Прогон (идёт)")).toBeInTheDocument();
  });
});

describe("аудит", () => {
  it("администратор видит записи, результат и детали", async () => {
    setup(["admin"]);
    renderWithProviders(<App />, "/audit");
    expect((await screen.findAllByText("job.create")).length).toBeGreaterThan(0);
    expect(screen.getAllByText("отказ").length).toBeGreaterThan(0);
    expect(screen.getAllByText("172.18.0.1").length).toBeGreaterThan(0);
    expect(screen.getByTestId("log-total")).toHaveTextContent("Записей: 2");
  });

  it("фильтры по пользователю и действию уходят в запрос", async () => {
    const fetchMock = setup(["admin"]);
    renderWithProviders(<App />, "/audit");
    await screen.findAllByText("job.create");
    const ui = userEvent.setup();
    await ui.type(screen.getByLabelText("Пользователь"), "viewer");
    await ui.type(screen.getByLabelText("Действие"), "job.create");
    await waitFor(
      () => {
        const q = new URL(forPath(fetchMock, "/api/audit").at(-1)!.url).searchParams;
        expect(q.get("username")).toBe("viewer");
        expect(q.get("action")).toBe("job.create");
      },
      { timeout: 3000 },
    );
  });

  it("оператор на странице аудита видит пояснение и не шлёт запрос; в меню пункта нет", async () => {
    const fetchMock = setup(["operator"]);
    renderWithProviders(<App />, "/audit");
    expect(await screen.findByText("Журнал аудита доступен только администратору.")).toBeInTheDocument();
    expect(forPath(fetchMock, "/api/audit")).toHaveLength(0);
    const nav = screen.getByRole("navigation");
    expect(within(nav).queryByRole("link", { name: "Аудит" })).not.toBeInTheDocument();
  });
});
