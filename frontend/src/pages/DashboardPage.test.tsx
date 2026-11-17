import { act, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { App } from "../App";
import { setCsrfToken } from "../api/csrf";
import { FakeEventSource, sampleSnapshot } from "../test/fakeEventSource";
import { json, mockFetch, user } from "../test/fetchMock";
import { renderWithProviders } from "../test/render";

const path = (r: Request) => new URL(r.url).pathname;

const JOB = {
  id: 7,
  name: "Прогон 0–999",
  status: "running",
  ids_total: 1000,
  ids_processed: 250,
  percent: 25,
  ids_per_s: 41.5,
  eta_s: 200,
  found: 14,
  items: { not_found: 200, forbidden: 3, failed: 2, downloading: 4, download_queued: 5, found: 1 },
  chunks: { leased: 3, pending: 9, done: 1 },
  files: 6,
  bytes: 5 * 1024 ** 2,
  bytes_per_s: 1024 * 512,
};

const WORKER = {
  id: 1,
  name: "worker-01",
  status: "online",
  threads: 16,
  last_heartbeat: "2026-11-17T12:00:00Z",
  disk_free: 10 * 1024 ** 3,
  resources: { cpu_percent: 37.5, disk_free: 9 * 1024 ** 3 },
  downloads: 2,
  leased_chunks: 1,
  work: [
    {
      job_id: 7,
      job_name: "Прогон 0–999",
      chunks: [{ start: 200_810_265, end: 200_810_289, ids_done: 10, ids_total: 25 }],
      downloads: 2,
      bytes_done: 14 * 1024 ** 2,
    },
  ],
};

const IDLE = { ...WORKER, id: 2, name: "worker-02", downloads: 0, leased_chunks: 0, work: [] };

function snapshot(job: Record<string, unknown> = {}) {
  return sampleSnapshot({
    jobs: [{ ...JOB, ...job }],
    workers: [WORKER],
    totals: { ids_per_s: 41.5, bytes_per_s: 524288, workers_online: 1, jobs_running: 1 },
  });
}

function setup(roles: string[]) {
  const fetchMock = mockFetch((req) => {
    const p = path(req);
    if (p === "/api/auth/me") return json(user(roles));
    if (p === "/api/jobs/7" && req.method === "GET") {
      return json({ id: 7, name: JOB.name, range_start: 0, range_end: 999, status: "running" });
    }
    return json({ id: 7, status: "pausing" });
  });
  renderWithProviders(<App />);
  return fetchMock;
}

async function showSnapshot(data: unknown = snapshot()) {
  await screen.findByRole("heading", { name: "Дашборд" });
  await vi.waitFor(() => expect(FakeEventSource.instances.length).toBeGreaterThan(0));
  act(() => FakeEventSource.last.emit("snapshot", data));
}

beforeEach(() => FakeEventSource.install());
afterEach(() => {
  setCsrfToken(null);
  vi.unstubAllGlobals();
});

describe("дашборд", () => {
  it("показывает цифры, посчитанные сервером", async () => {
    setup(["operator"]);
    await showSnapshot();
    expect((await screen.findAllByText("Прогон 0–999")).length).toBeGreaterThan(0);
    const stat = (label: string) => within(document.querySelector(`[data-stat="${label}"]`)!);
    expect(stat("Скорость").getByText(/41,5 id\/с/)).toBeInTheDocument();
    expect(stat("Осталось (ETA)").getByText("3 мин 20 с")).toBeInTheDocument();
    expect(stat("Скачано").getByText("5 МБ")).toBeInTheDocument();
    expect(stat("Найдено").getByText("14")).toBeInTheDocument();
    expect(stat("Не найдено").getByText("200")).toBeInTheDocument();
    expect(stat("Закрыто (403)").getByText("3")).toBeInTheDocument();
    expect(stat("Ошибки").getByText("2")).toBeInTheDocument();
    expect(screen.getByText(/250 из 1\s000/)).toBeInTheDocument();
    expect(screen.getByTestId("workers-online")).toHaveTextContent("работают 1, онлайн 1 из 1");
    expect(await screen.findByText(/Диапазон: 0 — 999/)).toBeInTheDocument();
  });

  it("без активных заданий пишет об этом, а занятость агентов берёт из снимка", async () => {
    setup(["viewer"]);
    await showSnapshot(sampleSnapshot({ workers: [IDLE] }));
    expect(await screen.findByText("Сейчас нет активных заданий.")).toBeInTheDocument();
    expect(screen.getByText(/Сейчас никто не работает/)).toBeInTheDocument();
  });

  it("пишет, какой агент на каком задании и что делает; свободных агентов не показывает", async () => {
    setup(["viewer"]);
    await showSnapshot(
      sampleSnapshot({
        jobs: [JOB],
        workers: [WORKER, IDLE],
        totals: { ids_per_s: 1, bytes_per_s: 0, workers_online: 2, jobs_running: 1 },
      }),
    );
    await screen.findAllByText("Прогон 0–999");
    const row = within(document.querySelector("[data-worker-work='1']") as HTMLElement);
    expect(row.getByText("worker-01")).toBeInTheDocument();
    expect(row.getByRole("link", { name: "Прогон 0–999" })).toHaveAttribute("href", "/jobs/7");
    expect(row.getByText(/id 200\s810\s265 – 200\s810\s289/)).toBeInTheDocument();
    expect(row.getByText(/10 из 25 · 40%/)).toBeInTheDocument();
    expect(row.getByText(/2 видео/)).toHaveTextContent("14 МБ");
    expect(document.querySelector("[data-worker-work='2']")).toBeNull();
    expect(screen.getByTestId("workers-online")).toHaveTextContent("работают 1, онлайн 2 из 2");
    expect(screen.getByRole("link", { name: "Все агенты" })).toHaveAttribute("href", "/workers");
  });

  it("старый сервер без поля work: блок просто пустой, ничего не падает", async () => {
    setup(["viewer"]);
    const old = { ...WORKER, work: undefined };
    await showSnapshot(sampleSnapshot({ jobs: [JOB], workers: [old] }));
    expect(await screen.findByText(/Сейчас никто не работает/)).toBeInTheDocument();
  });

  it("наблюдатель не видит кнопок управления, оператор видит", async () => {
    setup(["viewer"]);
    await showSnapshot();
    await screen.findAllByText("Прогон 0–999");
    expect(screen.queryByRole("button", { name: "Пауза" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Стоп" })).not.toBeInTheDocument();
  });

  it("оператор жмёт «Пауза»: уходит POST с CSRF-заголовком", async () => {
    const fetchMock = setup(["operator"]);
    await showSnapshot();
    await userEvent.setup().click(await screen.findByRole("button", { name: "Пауза" }));
    await vi.waitFor(() => {
      const sent = fetchMock.mock.calls.map((c) => c[0]).find((r) => path(r) === "/api/jobs/7/pause");
      expect(sent?.method).toBe("POST");
      expect(sent?.headers.get("X-CSRF-Token")).toBe("csrf-abc");
    });
  });

  it("«Стоп» сначала спрашивает подтверждение", async () => {
    const fetchMock = setup(["operator"]);
    await showSnapshot();
    const ui = userEvent.setup();
    await ui.click(await screen.findByRole("button", { name: "Стоп" }));
    const dialog = await screen.findByRole("dialog");
    const stopSent = () => fetchMock.mock.calls.some((c) => path(c[0]) === "/api/jobs/7/stop");
    expect(stopSent()).toBe(false);
    await ui.click(within(dialog).getByRole("button", { name: "Остановить" }));
    await vi.waitFor(() => expect(stopSent()).toBe(true));
  });

  it("после паузы и продолжения «Стоп» всё ещё открывает подтверждение", async () => {
    setup(["operator"]);
    await showSnapshot();
    const ui = userEvent.setup();
    await ui.click(await screen.findByRole("button", { name: "Пауза" }));
    act(() => FakeEventSource.last.emit("snapshot", snapshot({ status: "paused" })));
    await ui.click(await screen.findByRole("button", { name: "Продолжить" }));
    act(() => FakeEventSource.last.emit("snapshot", snapshot({ status: "running" })));
    await ui.click(await screen.findByRole("button", { name: "Стоп" }));
    expect(await screen.findByRole("dialog")).toBeInTheDocument();
  });

  it("при двух активных заданиях «Стоп» первого открывает подтверждение", async () => {
    setup(["operator"]);
    await showSnapshot(
      sampleSnapshot({
        jobs: [
          { ...JOB, id: 7 },
          { ...JOB, id: 8, name: "Второй" },
        ],
        workers: [WORKER],
        totals: { ids_per_s: 1, bytes_per_s: 0, workers_online: 1, jobs_running: 2 },
      }),
    );
    const stops = await screen.findAllByRole("button", { name: "Стоп" });
    expect(stops).toHaveLength(2);
    await userEvent.setup().click(stops[0]!);
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent("Прогон 0–999");
  });

  it("на паузе вместо «Пауза» предлагает «Продолжить»", async () => {
    setup(["operator"]);
    await showSnapshot(snapshot({ status: "paused" }));
    expect(await screen.findByRole("button", { name: "Продолжить" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Пауза" })).not.toBeInTheDocument();
  });

  it("у бесконечного диапазона нет процента и ETA", async () => {
    setup(["viewer"]);
    await showSnapshot(snapshot({ ids_total: null, percent: null, eta_s: null }));
    expect(await screen.findByText(/Проверено id: 250/)).toBeInTheDocument();
    const eta = document.querySelector('[data-stat="Осталось (ETA)"]')!;
    expect(eta).toHaveTextContent("—");
  });
});
