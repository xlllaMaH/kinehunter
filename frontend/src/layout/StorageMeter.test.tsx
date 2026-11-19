import { screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { App } from "../App";
import { setCsrfToken } from "../api/csrf";
import { FakeEventSource } from "../test/fakeEventSource";
import { json, mockFetch, user } from "../test/fetchMock";
import { renderWithProviders } from "../test/render";
import { storageColor } from "./StorageMeter";

const GB = 1024 ** 3;

beforeEach(() => {
  FakeEventSource.install();
  localStorage.clear();
});
afterEach(() => {
  setCsrfToken(null);
  vi.unstubAllGlobals();
});

async function openApp(storage: () => Response) {
  mockFetch((req) => {
    const path = new URL(req.url).pathname;
    if (path === "/api/media/storage") return storage();
    return json(user(["viewer"]));
  });
  renderWithProviders(<App />, "/nope");
  await screen.findByRole("navigation", { name: "Разделы" });
}

describe("полоска хранилища в боковой панели", () => {
  it("показывает занятое и общее место с процентом", async () => {
    await openApp(() =>
      json({ used_bytes: 20 * GB, total_bytes: 80 * GB, videos: 150 }),
    );
    const meter = await screen.findByTestId("storage-meter");
    expect(within(meter).getByText("Хранилище видео")).toBeInTheDocument();
    expect(within(meter).getByText(/20 ГБ из 80 ГБ/)).toBeInTheDocument();
    expect(within(meter).getByText(/25%/)).toBeInTheDocument();
    expect(within(meter).getByRole("progressbar")).toBeInTheDocument();
  });

  it("без известного потолка показывает только занятое место, без полоски", async () => {
    await openApp(() =>
      json({ used_bytes: 5 * GB, total_bytes: null, videos: 10 }),
    );
    const meter = await screen.findByTestId("storage-meter");
    expect(within(meter).getByText("5 ГБ")).toBeInTheDocument();
    expect(within(meter).queryByRole("progressbar")).not.toBeInTheDocument();
  });

  it("при ошибке запроса полоски нет, а не нули", async () => {
    await openApp(() => json({ code: "boom" }, 500));
    await screen.findByRole("navigation", { name: "Разделы" });
    expect(screen.queryByTestId("storage-meter")).not.toBeInTheDocument();
  });

  it("цвет меняется с 70% и с 90%", () => {
    expect(storageColor(10)).toBe("green");
    expect(storageColor(69.9)).toBe("green");
    expect(storageColor(70)).toBe("yellow");
    expect(storageColor(89.9)).toBe("yellow");
    expect(storageColor(90)).toBe("red");
    expect(storageColor(100)).toBe("red");
  });
});
