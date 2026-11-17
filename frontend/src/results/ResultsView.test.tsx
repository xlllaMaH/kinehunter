import { act, screen, waitFor } from "@testing-library/react";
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
    name: "Прогон",
    range_start: 0,
    range_end: 999,
    status: "running",
    chunk_size: 100,
    limits: {},
    workers: [],
    started_at: null,
    finished_at: null,
    created_at: "2026-11-17T10:00:00Z",
    updated_at: "2026-11-17T10:00:00Z",
    progress: { ids_total: 1000, ids_processed: 10, percent: 1, chunks: {}, items: {} },
    ...over,
  };
}

const item = (id: number, over: Record<string, unknown> = {}) => ({
  external_id: id,
  status: "completed",
  http_status: 200,
  attempts: 1,
  error: null,
  title: `Видео ${id}`,
  page_url: `https://site.example/v/${id}`,
  file_url: null,
  mime: null,
  size: null,
  file_path: null,
  file_size: 5 * 1024 ** 2,
  sha256: null,
  ...over,
});

function setup(roles: string[] = ["operator"], jobOver: Record<string, unknown> = {}, rows = [item(5), item(9, { status: "failed", error: "HTTP 500", file_size: null })]) {
  const fetchMock = mockFetch(async (req) => {
    const p = path(req);
    if (p === "/api/auth/me") return json(user(roles));
    if (p === "/api/jobs/7/items/retry") {
      return json({ items_reset: 4, chunks_created: 1, chunks_reset: 0, skipped: 0 });
    }
    if (p === "/api/jobs/7/items") return json({ items: rows, total: 120, limit: 50, offset: 0 });
    if (p === "/api/jobs/7") return json(job(jobOver));
    if (p === "/api/jobs") return json({ items: [job(jobOver), job({ id: 8, name: "Другой" })], total: 2, limit: 20, offset: 0 });
    return json({}, 404);
  });
  return fetchMock;
}

const calls = (m: ReturnType<typeof mockFetch>) => m.mock.calls.map((c) => c[0] as Request);
const itemCalls = (m: ReturnType<typeof mockFetch>) => calls(m).filter((r) => path(r) === "/api/jobs/7/items");

beforeEach(() => FakeEventSource.install());
afterEach(() => {
  setCsrfToken(null);
  vi.unstubAllGlobals();
});

describe("результаты в карточке задания", () => {
  it("показывает строки, статусы, размер, ошибку и общее число", async () => {
    setup();
    renderWithProviders(<App />, "/jobs/7?tab=results");
    expect((await screen.findAllByText("Видео 5")).length).toBeGreaterThan(0);
    expect(screen.getAllByText("скачано").length).toBeGreaterThan(0);
    expect(screen.getAllByText("5 МБ").length).toBeGreaterThan(0);
    expect(screen.getAllByText("HTTP 500").length).toBeGreaterThan(0);
    expect(screen.getByTestId("items-total")).toHaveTextContent("Найдено строк: 120");
    expect(document.querySelector('a[href="https://site.example/v/5"]')).toHaveAttribute("rel", "noopener noreferrer");
  });

  it("фильтры уходят в запрос: id, название с задержкой, страница сбрасывается", async () => {
    const fetchMock = setup();
    renderWithProviders(<App />, "/jobs/7?tab=results");
    await screen.findAllByText("Видео 5");
    const ui = userEvent.setup();
    await ui.type(screen.getByLabelText("id от"), "10");
    await ui.type(screen.getByLabelText("Название содержит"), "Урок");
    await waitFor(
      () => {
        const last = new URL(itemCalls(fetchMock).at(-1)!.url).searchParams;
        expect(last.get("id_from")).toBe("10");
        expect(last.get("title")).toBe("Урок");
        expect(last.get("offset")).toBe("0");
      },
      { timeout: 3000 },
    );
  });

  it("плохое число в фильтре подсвечивается и не уходит в запрос", async () => {
    const fetchMock = setup();
    renderWithProviders(<App />, "/jobs/7?tab=results");
    await screen.findAllByText("Видео 5");
    await userEvent.setup().type(screen.getByLabelText("id до"), "abc");
    expect(screen.getByText("Нужно целое число")).toBeInTheDocument();
    await waitFor(() => expect(itemCalls(fetchMock).every((r) => !new URL(r.url).searchParams.has("id_to"))).toBe(true));
  });

  it("ссылка «Скачать CSV» несёт те же фильтры", async () => {
    setup();
    renderWithProviders(<App />, "/jobs/7?tab=results");
    await screen.findAllByText("Видео 5");
    await userEvent.setup().type(screen.getByLabelText("id от"), "100");
    const link = screen.getByRole("link", { name: "Скачать CSV" });
    await waitFor(() => {
      const url = new URL(link.getAttribute("href")!, "http://x");
      expect(url.pathname).toBe("/api/jobs/7/items");
      expect(url.searchParams.get("format")).toBe("csv");
      expect(url.searchParams.get("id_from")).toBe("100");
    });
    expect(link).toHaveAttribute("download");
  });

  it("«Повторить ошибочные»: POST с CSRF и сообщение о результате", async () => {
    const fetchMock = setup();
    renderWithProviders(<App />, "/jobs/7?tab=results");
    await screen.findAllByText("Видео 5");
    await userEvent.setup().click(screen.getByRole("button", { name: "Повторить ошибочные" }));
    await waitFor(() => expect(calls(fetchMock).some((r) => path(r) === "/api/jobs/7/items/retry")).toBe(true));
    const req = calls(fetchMock).find((r) => path(r) === "/api/jobs/7/items/retry")!;
    expect(req.method).toBe("POST");
    expect(req.headers.get("X-CSRF-Token")).toBe("csrf-abc");
    expect(await screen.findByText(/Вернули в проверку: id 4, новых блоков 1/)).toBeInTheDocument();
  });

  it("наблюдатель не видит повтор, но CSV ему доступен", async () => {
    setup(["viewer"]);
    renderWithProviders(<App />, "/jobs/7?tab=results");
    await screen.findAllByText("Видео 5");
    expect(screen.queryByRole("button", { name: "Повторить ошибочные" })).not.toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Скачать CSV" })).toBeInTheDocument();
  });

  it("у завершённого задания повтор недоступен", async () => {
    setup(["operator"], { status: "completed" });
    renderWithProviders(<App />, "/jobs/7?tab=results");
    await screen.findAllByText("Видео 5");
    expect(screen.getByRole("button", { name: "Повторить ошибочные" })).toBeDisabled();
  });

  it("пустой ответ: сообщение вместо таблицы", async () => {
    setup(["operator"], {}, []);
    renderWithProviders(<App />, "/jobs/7?tab=results");
    expect(await screen.findByText("Подходящих строк нет.")).toBeInTheDocument();
  });
});

describe("страница «Результаты»", () => {
  it("по умолчанию берёт идущее задание из потока и даёт сменить задание", async () => {
    const fetchMock = setup();
    renderWithProviders(<App />, "/results");
    await vi.waitFor(() => expect(FakeEventSource.instances.length).toBeGreaterThan(0));
    act(() => FakeEventSource.last.emit("snapshot", sampleSnapshot({ jobs: [{ id: 7, name: "Прогон", status: "running", percent: 1, ids_processed: 10, ids_total: 1000, items: {}, chunks: {} }] })));
    expect((await screen.findAllByText("Видео 5")).length).toBeGreaterThan(0);
    expect(screen.getByDisplayValue("Прогон (идёт)")).toBeInTheDocument();
    expect(itemCalls(fetchMock).length).toBeGreaterThan(0);
  });
});
