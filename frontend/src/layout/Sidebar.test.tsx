import { act, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { App } from "../App";
import { setCsrfToken } from "../api/csrf";
import { FakeEventSource, sampleSnapshot } from "../test/fakeEventSource";
import { json, mockFetch, user } from "../test/fetchMock";
import { renderWithProviders } from "../test/render";

const realMatchMedia = window.matchMedia;

function desktop(matches: boolean) {
  window.matchMedia = ((query: string) => ({
    matches,
    media: query,
    onchange: null,
    addEventListener: () => {},
    removeEventListener: () => {},
    addListener: () => {},
    removeListener: () => {},
    dispatchEvent: () => false,
  })) as typeof window.matchMedia;
}

beforeEach(() => {
  FakeEventSource.install();
  localStorage.clear();
});

afterEach(() => {
  setCsrfToken(null);
  window.matchMedia = realMatchMedia;
  vi.unstubAllGlobals();
});

async function openApp(roles: string[] = ["operator"], route = "/nope") {
  mockFetch(() => json(user(roles)));
  renderWithProviders(<App />, route);
  return within(await screen.findByRole("navigation", { name: "Разделы" }));
}

describe("боковая панель", () => {
  it("делит разделы на две группы, а Аудит показывает только admin", async () => {
    const nav = await openApp(["operator"]);
    expect(nav.getByText("Управление")).toBeInTheDocument();
    expect(nav.getByText("Журналы")).toBeInTheDocument();
    for (const name of ["Дашборд", "Задания", "Агенты", "Загрузки", "Результаты", "События"]) {
      expect(nav.getByRole("link", { name })).toBeInTheDocument();
    }
    expect(nav.queryByRole("link", { name: "Аудит" })).not.toBeInTheDocument();
  });

  it("админ видит Аудит", async () => {
    const nav = await openApp(["admin"]);
    expect(nav.getByRole("link", { name: "Аудит" })).toBeInTheDocument();
  });

  it("на вложенной странице подсвечен её раздел, а не «Дашборд»", async () => {
    const nav = await openApp(["operator"], "/results/something");
    expect(nav.getByRole("link", { name: "Результаты" })).toHaveAttribute("data-active", "true");
    expect(nav.getByRole("link", { name: "Дашборд" })).not.toHaveAttribute("data-active");
  });

  it("показывает живые индикаторы только пока данные свежие", async () => {
    const nav = await openApp();
    expect(nav.queryByLabelText(/Идёт заданий/)).not.toBeInTheDocument();
    await vi.waitFor(() => expect(FakeEventSource.instances.length).toBeGreaterThan(0));
    act(() =>
      FakeEventSource.last.emit(
        "snapshot",
        sampleSnapshot({
          workers: [
            { id: 1, name: "worker-01", status: "online" },
            { id: 2, name: "worker-02", status: "online" },
            { id: 3, name: "worker-03", status: "offline" },
          ],
          totals: { ids_per_s: 0, bytes_per_s: 0, workers_online: 2, jobs_running: 2 },
        }),
      ),
    );
    expect(await nav.findByLabelText("Идёт заданий: 2")).toHaveTextContent("2");
    expect(nav.getByLabelText("Агентов онлайн: 2 из 3")).toBeInTheDocument();
  });

  it("на компьютере сворачивается в значки, подписи остаются доступными и выбор запоминается", async () => {
    desktop(true);
    const nav = await openApp();
    expect(nav.getByText("Управление")).toBeInTheDocument();
    const ui = userEvent.setup();
    await ui.click(screen.getByRole("button", { name: "Свернуть меню" }));
    expect(nav.queryByText("Управление")).not.toBeInTheDocument();
    expect(nav.getByRole("link", { name: "Задания" })).toBeInTheDocument(); // имя через aria-label
    expect(localStorage.getItem("lab1.sidebar.collapsed")).toBe("1");
    expect(screen.getByRole("button", { name: "Развернуть меню" })).toHaveAttribute("aria-expanded", "false");
  });

  it("запомненное сворачивание применяется при следующем открытии", async () => {
    desktop(true);
    localStorage.setItem("lab1.sidebar.collapsed", "1");
    const nav = await openApp();
    expect(nav.queryByText("Управление")).not.toBeInTheDocument();
  });

  it("на телефоне меню всегда полное, даже если на компьютере оно свёрнуто", async () => {
    desktop(false);
    localStorage.setItem("lab1.sidebar.collapsed", "1");
    const nav = await openApp();
    expect(nav.getByText("Управление")).toBeInTheDocument();
  });
});
