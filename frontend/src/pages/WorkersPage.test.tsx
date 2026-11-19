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
      swap_used: 0,
      swap_total: 1 * GB,
      disk_used: 10 * GB,
      disk_total: 60 * GB,
      disk_free: 50 * GB,
      net_bytes_sent: 3 * GB,
      net_bytes_recv: 5 * GB,
    },
    downloads: 2,
    leased_chunks: 3,
    work: [
      {
        job_id: 7,
        job_name: "Прогон",
        chunks: [{ start: 100, end: 199, ids_done: 40, ids_total: 100 }],
        downloads: 2,
        bytes_done: 5 * 1024 ** 2,
      },
    ],
    ...over,
  };
}

function setup(
  roles: string[],
  workers = [
    liveWorker(),
    liveWorker({ id: 2, name: "worker-02", threads: 32 }),
  ],
) {
  const fetchMock = mockFetch((req) => {
    const p = path(req);
    if (p === "/api/auth/me") return json(user(roles));
    if (p === "/api/workers") {
      return json(
        workers.map((w) => ({
          id: w.id,
          name: w.name,
          version: "0.6.0",
          status: w.status,
          last_heartbeat: null,
          threads: w.threads,
          disk_free: 1,
          live: null,
        })),
      );
    }
    if (p === "/api/workers/1/rotate-token")
      return json({ rotated: true, grace_s: 12 });
    if (p === "/api/workers/1" && req.method === "DELETE")
      return new Response(null, { status: 204 });
    return json({
      id: 1,
      name: "worker-01",
      version: "0.6.0",
      status: "online",
      last_heartbeat: null,
      threads: 16,
      disk_free: 1,
      live: null,
    });
  });
  renderWithProviders(<App />, "/workers");
  return fetchMock;
}

async function showWorkers(workers: unknown[]) {
  await screen.findByRole("heading", { name: "Агенты", level: 2 });
  await vi.waitFor(() =>
    expect(FakeEventSource.instances.length).toBeGreaterThan(0),
  );
  act(() => FakeEventSource.last.emit("snapshot", sampleSnapshot({ workers })));
}

/** Открывает панель «Подробнее» первого агента и возвращает её содержимое. */
async function openDetails(
  ui: ReturnType<typeof userEvent.setup>,
  name = "worker-01",
) {
  await ui.click(
    await screen.findByRole("button", { name: `Подробнее: ${name}` }),
  );
  return within(await screen.findByRole("dialog"));
}

const calls = (m: ReturnType<typeof mockFetch>) =>
  m.mock.calls.map((c) => c[0] as Request);

beforeEach(() => FakeEventSource.install());
afterEach(() => {
  setCsrfToken(null);
  vi.unstubAllGlobals();
});

describe("агенты", () => {
  it("в карточке только имя, heartbeat, CPU, память и диск", async () => {
    setup(["admin"]);
    await showWorkers([
      liveWorker(),
      liveWorker({ id: 2, name: "worker-02", threads: 32 }),
    ]);
    const card = (
      await screen.findByRole("heading", { name: "worker-01" })
    ).closest("[data-worker]") as HTMLElement;
    expect(within(card).getByTestId("heartbeat")).toHaveTextContent(
      /Heartbeat: \d+ с назад/,
    );
    expect(within(card).getByText("37,5%")).toBeInTheDocument();
    expect(within(card).getByText("2 ГБ из 8 ГБ")).toBeInTheDocument();
    expect(within(card).getByText(/занято 10 ГБ из 60 ГБ/)).toBeInTheDocument();
    expect(document.querySelectorAll("[data-worker]")).toHaveLength(2);
    // всё остальное спрятано за «Подробнее»
    for (const hidden of [
      /Потоков/,
      /Загрузок/,
      /Блоков в работе/,
      /v0\.6\.0/,
      /Нагрузка/,
    ]) {
      expect(within(card).queryByText(hidden)).not.toBeInTheDocument();
    }
    expect(
      within(card).queryByRole("button", { name: "Отключить" }),
    ).not.toBeInTheDocument();
    expect(
      within(card).getByRole("button", { name: "Подробнее: worker-01" }),
    ).toBeInTheDocument();
  });

  it("«Подробнее» открывает состояние, текущую работу и ресурсы", async () => {
    setup(["viewer"]);
    await showWorkers([liveWorker()]);
    const details = await openDetails(userEvent.setup());
    expect(details.getByText("онлайн")).toBeInTheDocument();
    expect(await details.findByText("версия 0.6.0")).toBeInTheDocument();
    expect(details.getByText("Потоков").nextSibling).toHaveTextContent("16");
    expect(details.getByText("Блоков в работе").nextSibling).toHaveTextContent(
      "3",
    );
    expect(details.getByRole("link", { name: "Прогон" })).toHaveAttribute(
      "href",
      "/jobs/7",
    );
    expect(
      details.getByText(/Блок id 100 – 199: 40 из 100/),
    ).toBeInTheDocument();
    expect(details.getByText(/Скачивает видео: 2/)).toBeInTheDocument();
    expect(details.getByText("0,5 / 0,4 / 0,3")).toBeInTheDocument();
    expect(details.getByText("3 ГБ / 5 ГБ")).toBeInTheDocument();
  });

  it("свободному агенту панель так и пишет", async () => {
    setup(["viewer"]);
    await showWorkers([liveWorker({ work: [] })]);
    const details = await openDetails(userEvent.setup());
    expect(details.getByText("Сейчас свободен.")).toBeInTheDocument();
  });

  it("наблюдатель не видит кнопок управления даже в панели", async () => {
    setup(["viewer"]);
    await showWorkers([liveWorker()]);
    const details = await openDetails(userEvent.setup());
    expect(
      details.queryByRole("button", { name: "Отключить" }),
    ).not.toBeInTheDocument();
    expect(
      details.queryByRole("button", { name: "Применить" }),
    ).not.toBeInTheDocument();
    expect(
      details.queryByRole("button", { name: "Сменить токен" }),
    ).not.toBeInTheDocument();
  });

  it("оператор меняет потоки и отключает агента, но токен менять не может", async () => {
    const fetchMock = setup(["operator"]);
    await showWorkers([liveWorker()]);
    const ui = userEvent.setup();
    const details = await openDetails(ui);
    const threads = details.getByLabelText("Потоки");
    await ui.clear(threads);
    await ui.type(threads, "24");
    await ui.click(details.getByRole("button", { name: "Применить" }));
    await waitFor(() =>
      expect(calls(fetchMock).some((r) => r.method === "PATCH")).toBe(true),
    );
    const patch = calls(fetchMock).find((r) => r.method === "PATCH")!;
    expect(path(patch)).toBe("/api/workers/1");
    expect(patch.headers.get("X-CSRF-Token")).toBe("csrf-abc");
    expect(await patch.clone().json()).toEqual({ threads: 24 });

    await ui.click(details.getByRole("button", { name: "Отключить" }));
    await waitFor(() =>
      expect(calls(fetchMock).filter((r) => r.method === "PATCH")).toHaveLength(
        2,
      ),
    );
    expect(
      await calls(fetchMock)
        .filter((r) => r.method === "PATCH")[1]!
        .clone()
        .json(),
    ).toEqual({ enabled: false });
    expect(
      details.queryByRole("button", { name: "Сменить токен" }),
    ).not.toBeInTheDocument();
  });

  it("у отключённого агента кнопка «Включить»", async () => {
    setup(["operator"]);
    await showWorkers([liveWorker({ status: "disabled" })]);
    const details = await openDetails(userEvent.setup());
    expect(
      details.getByRole("button", { name: "Включить" }),
    ).toBeInTheDocument();
  });

  it("не даёт отправить плохое число потоков", async () => {
    const fetchMock = setup(["operator"]);
    await showWorkers([liveWorker()]);
    const ui = userEvent.setup();
    const details = await openDetails(ui);
    const threads = details.getByLabelText("Потоки");
    await ui.clear(threads);
    await ui.type(threads, "0");
    expect(details.getByRole("button", { name: "Применить" })).toBeDisabled();
    expect(calls(fetchMock).some((r) => r.method === "PATCH")).toBe(false);
  });

  it("администратор меняет токен после подтверждения, токен в ответе не нужен", async () => {
    const fetchMock = setup(["admin"]);
    await showWorkers([liveWorker()]);
    const ui = userEvent.setup();
    const details = await openDetails(ui);
    await ui.click(details.getByRole("button", { name: "Сменить токен" }));
    const confirm = within(
      await screen.findByRole("dialog", { name: "Сменить токен агента?" }),
    );
    expect(
      calls(fetchMock).some((r) => path(r).endsWith("/rotate-token")),
    ).toBe(false);
    await ui.click(confirm.getByRole("button", { name: "Сменить" }));
    await waitFor(() =>
      expect(
        calls(fetchMock).some((r) => path(r) === "/api/workers/1/rotate-token"),
      ).toBe(true),
    );
    const req = calls(fetchMock).find((r) =>
      path(r).endsWith("/rotate-token"),
    )!;
    expect(req.method).toBe("POST");
    expect(req.headers.get("X-CSRF-Token")).toBe("csrf-abc");
  });

  it("администратор удаляет отключённого агента после подтверждения", async () => {
    const fetchMock = setup(["admin"]);
    await showWorkers([liveWorker({ status: "disabled" })]);
    const ui = userEvent.setup();
    const details = await openDetails(ui);
    await ui.click(details.getByRole("button", { name: "Удалить агента" }));
    const confirm = within(
      await screen.findByRole("dialog", { name: "Удалить агента?" }),
    );
    expect(
      confirm.getByText(/systemctl disable --now vd-agent/),
    ).toBeInTheDocument();
    expect(calls(fetchMock).some((r) => r.method === "DELETE")).toBe(false); // до подтверждения ничего
    await ui.click(confirm.getByRole("button", { name: "Удалить" }));
    await waitFor(() =>
      expect(
        calls(fetchMock).some(
          (r) => r.method === "DELETE" && path(r) === "/api/workers/1",
        ),
      ).toBe(true),
    );
    const req = calls(fetchMock).find((r) => r.method === "DELETE")!;
    expect(req.headers.get("X-CSRF-Token")).toBe("csrf-abc");
  });

  it("работающего агента удалить нельзя: кнопка неактивна", async () => {
    setup(["admin"]);
    await showWorkers([liveWorker({ status: "online" })]);
    const ui = userEvent.setup();
    const details = await openDetails(ui);
    expect(
      details.getByRole("button", { name: "Удалить агента" }),
    ).toBeDisabled();
  });

  it("оператор кнопки удаления не видит", async () => {
    setup(["operator"]);
    await showWorkers([liveWorker({ status: "disabled" })]);
    const ui = userEvent.setup();
    const details = await openDetails(ui);
    expect(
      details.queryByRole("button", { name: "Удалить агента" }),
    ).not.toBeInTheDocument();
  });

  it("цифры в открытой панели обновляются вместе со снимком", async () => {
    setup(["viewer"]);
    await showWorkers([liveWorker()]);
    const details = await openDetails(userEvent.setup());
    expect(details.getByText("Блоков в работе").nextSibling).toHaveTextContent(
      "3",
    );
    act(() =>
      FakeEventSource.last.emit(
        "snapshot",
        sampleSnapshot({ workers: [liveWorker({ leased_chunks: 5 })] }),
      ),
    );
    await waitFor(() =>
      expect(
        details.getByText("Блоков в работе").nextSibling,
      ).toHaveTextContent("5"),
    );
  });

  it("без данных от потока ждёт, а не падает", async () => {
    setup(["viewer"]);
    expect(await screen.findByText("Ждём первые данные…")).toBeInTheDocument();
  });
});
