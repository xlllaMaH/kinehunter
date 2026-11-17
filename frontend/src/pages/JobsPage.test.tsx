import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { App } from "../App";
import { setCsrfToken } from "../api/csrf";
import { FakeEventSource, sampleSnapshot } from "../test/fakeEventSource";
import { json, mockFetch, user } from "../test/fetchMock";
import { renderWithProviders } from "../test/render";

const path = (r: Request) => new URL(r.url).pathname;

function job(over: Record<string, unknown> = {}) {
  return {
    id: 7,
    name: "Прогон 0–999",
    range_start: 0,
    range_end: 999,
    status: "created",
    chunk_size: 100,
    limits: { rps: 20 },
    workers: [],
    started_at: null,
    finished_at: null,
    created_at: "2026-11-17T10:00:00Z",
    updated_at: "2026-11-17T10:00:00Z",
    progress: { ids_total: 1000, ids_processed: 0, percent: 0, chunks: {}, items: {} },
    ...over,
  };
}

const WORKERS = [
  { id: 1, name: "worker-01", version: "1", status: "online", last_heartbeat: null, threads: 16, disk_free: 1, live: null },
  { id: 2, name: "worker-02", version: "1", status: "online", last_heartbeat: null, threads: 32, disk_free: 1, live: null },
];

interface Setup {
  roles?: string[];
  jobs?: ReturnType<typeof job>[];
  onCreate?: (req: Request) => Response;
}

function setup({ roles = ["operator"], jobs = [job()], onCreate }: Setup = {}) {
  const fetchMock = mockFetch(async (req) => {
    const p = path(req);
    if (p === "/api/auth/me") return json(user(roles));
    if (p === "/api/workers") return json(WORKERS);
    if (p === "/api/jobs" && req.method === "GET") {
      return json({ items: jobs, total: jobs.length, limit: 20, offset: 0 });
    }
    if (p === "/api/jobs" && req.method === "POST") {
      return onCreate ? onCreate(req) : json(job({ id: 99, name: "Новое" }), 201);
    }
    const m = /^\/api\/jobs\/(\d+)$/.exec(p);
    if (m && req.method === "GET") return json(jobs.find((j) => j.id === Number(m[1])) ?? job({ id: Number(m[1]), name: "Новое" }));
    return json(job());
  });
  return fetchMock;
}

const calls = (fetchMock: ReturnType<typeof mockFetch>) => fetchMock.mock.calls.map((c) => c[0] as Request);

beforeEach(() => FakeEventSource.install());
afterEach(() => {
  setCsrfToken(null);
  vi.unstubAllGlobals();
});

describe("список заданий", () => {
  it("показывает задания, ссылку на карточку и кнопку «Запустить» оператору", async () => {
    setup();
    renderWithProviders(<App />, "/jobs");
    const link = await screen.findAllByRole("link", { name: "Прогон 0–999" });
    expect(link[0]).toHaveAttribute("href", "/jobs/7");
    expect((await screen.findAllByRole("button", { name: "Запустить" })).length).toBeGreaterThan(0);
    expect(screen.getByRole("button", { name: "Новое задание" })).toBeInTheDocument();
  });

  it("наблюдатель не видит ни «Новое задание», ни кнопок управления", async () => {
    setup({ roles: ["viewer"] });
    renderWithProviders(<App />, "/jobs");
    await screen.findAllByRole("link", { name: "Прогон 0–999" });
    expect(screen.queryByRole("button", { name: "Новое задание" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Запустить" })).not.toBeInTheDocument();
  });

  it("статус и прогресс активного задания берёт из живого потока", async () => {
    setup({ jobs: [job({ status: "running" })] });
    renderWithProviders(<App />, "/jobs");
    await screen.findAllByRole("link", { name: "Прогон 0–999" });
    await vi.waitFor(() => expect(FakeEventSource.instances.length).toBeGreaterThan(0));
    act(() =>
      FakeEventSource.last.emit(
        "snapshot",
        sampleSnapshot({
          jobs: [{ id: 7, name: "Прогон 0–999", status: "pausing", percent: 42.5, ids_processed: 425, ids_total: 1000, items: {}, chunks: {} }],
        }),
      ),
    );
    expect((await screen.findAllByText("ставится на паузу")).length).toBeGreaterThan(0);
    expect(screen.getAllByText(/42,5%/).length).toBeGreaterThan(0);
  });
});

describe("создание задания", () => {
  async function openForm() {
    renderWithProviders(<App />, "/jobs");
    const ui = userEvent.setup();
    await ui.click(await screen.findByRole("button", { name: "Новое задание" }));
    return { ui, dialog: await screen.findByRole("dialog") };
  }

  it("отправляет тело в формате API с CSRF-заголовком и ведёт на карточку", async () => {
    const fetchMock = setup();
    const { ui, dialog } = await openForm();
    await ui.type(within(dialog).getByLabelText("Название"), "  Мой прогон ");
    await ui.type(within(dialog).getByLabelText("по id"), "4999");
    await ui.type(within(dialog).getByLabelText("Лимит запросов в секунду (RPS)"), "12,5");
    await ui.click(await within(dialog).findByLabelText(/worker-02/));
    await ui.type(within(dialog).getByLabelText("Потоки worker-02"), "8");
    await ui.click(within(dialog).getByRole("checkbox", { name: "Запустить сразу после создания" }));
    await ui.click(within(dialog).getByRole("button", { name: "Создать" }));

    await waitFor(() => expect(calls(fetchMock).some((r) => r.method === "POST" && path(r) === "/api/jobs")).toBe(true));
    const req = calls(fetchMock).find((r) => r.method === "POST" && path(r) === "/api/jobs")!;
    expect(req.headers.get("X-CSRF-Token")).toBe("csrf-abc");
    expect(await req.clone().json()).toEqual({
      name: "Мой прогон",
      range_start: 0,
      range_end: 4999,
      chunk_size: 1000,
      limits: { rps: 12.5 },
      workers: [{ worker_id: 2, threads: 8 }],
      autostart: true,
    });
    expect(await screen.findByRole("heading", { name: "Новое" })).toBeInTheDocument();
  });

  it("не отправляет форму с ошибками и показывает подсказки", async () => {
    const fetchMock = setup();
    const { ui, dialog } = await openForm();
    await ui.click(within(dialog).getByRole("button", { name: "Создать" }));
    expect(await within(dialog).findByText("Введите название")).toBeInTheDocument();
    expect(within(dialog).getByText(/Укажите конец/)).toBeInTheDocument();
    expect(calls(fetchMock).some((r) => r.method === "POST" && path(r) === "/api/jobs")).toBe(false);
  });

  it("ошибку сервера 422 показывает в форме и не закрывает её", async () => {
    setup({
      onCreate: () => json({ code: "invalid_job", detail: "unknown workers: [5]" }, 422),
    });
    const { ui, dialog } = await openForm();
    await ui.type(within(dialog).getByLabelText("Название"), "X");
    await ui.type(within(dialog).getByLabelText("по id"), "10");
    await ui.click(within(dialog).getByRole("button", { name: "Создать" }));
    expect(await within(dialog).findByRole("alert")).toHaveTextContent("unknown workers: [5]");
    expect(screen.getByRole("dialog")).toBeInTheDocument();
  });
});

describe("карточка задания", () => {
  it("лимиты: уходит только изменённое поле", async () => {
    const fetchMock = setup({ jobs: [job({ limits: { rps: 20, threads: 8 } })] });
    renderWithProviders(<App />, "/jobs/7");
    const ui = userEvent.setup();
    const rps = await screen.findByLabelText("Лимит запросов в секунду (RPS)");
    await ui.clear(rps);
    await ui.type(rps, "35");
    await ui.click(screen.getByRole("button", { name: "Сохранить" }));
    await waitFor(() => expect(calls(fetchMock).some((r) => r.method === "PATCH")).toBe(true));
    const patch = calls(fetchMock).find((r) => r.method === "PATCH")!;
    expect(patch.headers.get("X-CSRF-Token")).toBe("csrf-abc");
    expect(await patch.clone().json()).toEqual({ limits: { rps: 35 } });
  });

  it("наблюдатель видит лимиты только для чтения и без кнопки «Сохранить»", async () => {
    setup({ roles: ["viewer"], jobs: [job({ limits: { rps: 20 } })] });
    renderWithProviders(<App />, "/jobs/7");
    expect(await screen.findByLabelText("Лимит запросов в секунду (RPS)")).toHaveAttribute("readonly");
    expect(screen.queryByRole("button", { name: "Сохранить" })).not.toBeInTheDocument();
  });

  it("вкладка «Агенты»: подключение агента с потоками", async () => {
    const fetchMock = setup();
    renderWithProviders(<App />, "/jobs/7?tab=agents");
    const ui = userEvent.setup();
    const row = (await screen.findByText("worker-02")).closest("[data-worker-row]") as HTMLElement;
    await ui.type(within(row).getByLabelText(/Потоки worker-02/), "4");
    await ui.click(within(row).getByRole("button", { name: "Подключить" }));
    await waitFor(() =>
      expect(calls(fetchMock).some((r) => r.method === "POST" && path(r) === "/api/jobs/7/workers/2")).toBe(true),
    );
    const req = calls(fetchMock).find((r) => path(r) === "/api/jobs/7/workers/2")!;
    expect(await req.clone().json()).toEqual({ threads: 4 });
  });

  it("у неактивного задания показывает итоговые счётчики вместо скорости", async () => {
    setup({
      jobs: [
        job({
          status: "completed",
          progress: { ids_total: 1000, ids_processed: 1000, percent: 100, chunks: { done: 10 }, items: { not_found: 900, completed: 50 } },
        }),
      ],
    });
    renderWithProviders(<App />, "/jobs/7");
    expect(await screen.findByText("Результаты по статусам")).toBeInTheDocument();
    expect(screen.getByText("не найдено")).toBeInTheDocument();
    expect(screen.queryByText("Скорость")).not.toBeInTheDocument();
  });
});
