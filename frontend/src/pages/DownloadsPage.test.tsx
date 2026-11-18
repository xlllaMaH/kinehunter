import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { App } from "../App";
import { setCsrfToken } from "../api/csrf";
import { FakeEventSource } from "../test/fakeEventSource";
import { json, mockFetch, user } from "../test/fetchMock";
import { renderWithProviders } from "../test/render";

const path = (r: Request) => new URL(r.url).pathname;

const video = (id: number, over: Record<string, unknown> = {}) => ({
  external_id: id,
  title: `Урок ${id}`,
  size: 5 * 1024 ** 2,
  sha256: "a".repeat(64),
  available: true,
  worker: "worker-01",
  thumbnail_url: `/s3/videos/${id}/thumb.jpg?X-Amz-Signature=t${id}`,
  downloaded_at: "2026-11-18T10:00:00Z",
  uploaded_at: "2026-11-18T10:01:00Z",
  ...over,
});

function setup(
  roles: string[] = ["viewer"],
  rows = [video(5), video(9, { title: null, available: false, uploaded_at: null, worker: null, thumbnail_url: null })],
  playResponse: () => Response = () => json({ url: "/s3/videos/5/video.mp4?X-Amz-Signature=abc", mime: "video/mp4", expires_in: 3600 }),
) {
  return mockFetch(async (req) => {
    const p = path(req);
    if (p === "/api/auth/me") return json(user(roles));
    if (p === "/api/media") return json({ items: rows, total: 51, limit: 24, offset: 0 });
    if (/^\/api\/media\/\d+\/play$/.test(p)) return playResponse();
    return json({}, 404);
  });
}

const calls = (m: ReturnType<typeof mockFetch>) => m.mock.calls.map((c) => c[0] as Request);
const mediaCalls = (m: ReturnType<typeof mockFetch>) => calls(m).filter((r) => path(r) === "/api/media");

beforeEach(() => FakeEventSource.install());
afterEach(() => {
  setCsrfToken(null);
  vi.unstubAllGlobals();
});

describe("страница «Загрузки»", () => {
  it("пункт меню виден и viewer, и ведёт на страницу", async () => {
    setup(["viewer"]);
    renderWithProviders(<App />, "/downloads");
    const nav = within(await screen.findByRole("navigation", { name: "Разделы" }));
    expect(nav.getByRole("link", { name: "Загрузки" })).toHaveAttribute("data-active", "true");
    expect(await screen.findByRole("heading", { name: "Загрузки" })).toBeInTheDocument();
  });

  it("показывает карточки: название, id, размер, агента и общее число", async () => {
    setup();
    renderWithProviders(<App />, "/downloads");
    expect(await screen.findByText("Урок 5")).toBeInTheDocument();
    expect(screen.getByText(/id 5 · 5 МБ/)).toBeInTheDocument();
    expect(screen.getByText(/агент worker-01/)).toBeInTheDocument();
    expect(screen.getByTestId("media-total")).toHaveTextContent("Найдено видео: 51");
    // без названия: подпись по id
    expect(screen.getByText("Видео 9")).toBeInTheDocument();
  });

  it("по умолчанию просит только доступные, переключатель показывает остальные", async () => {
    const fetchMock = setup();
    renderWithProviders(<App />, "/downloads");
    await screen.findByText("Урок 5");
    expect(new URL(mediaCalls(fetchMock)[0]!.url).searchParams.get("available")).toBe("true");
    await userEvent.setup().click(screen.getByLabelText("Показывать и те, что только на агенте"));
    await waitFor(() => {
      expect(new URL(mediaCalls(fetchMock).at(-1)!.url).searchParams.get("available")).toBe("false");
    });
  });

  it("недоступное видео помечено и не открывает плеер", async () => {
    const fetchMock = setup();
    renderWithProviders(<App />, "/downloads");
    await screen.findByText("Урок 5");
    expect(screen.getByText("только на агенте")).toBeInTheDocument();
    const card = document.querySelector('[data-video="9"]') as HTMLElement;
    await userEvent.setup().click(within(card).getByRole("button", { name: "Смотреть" }));
    expect(calls(fetchMock).some((r) => path(r).endsWith("/play"))).toBe(false);
    expect(screen.queryByTestId("player")).not.toBeInTheDocument();
  });

  it("поиск уходит в запрос с задержкой и сбрасывает страницу", async () => {
    const fetchMock = setup();
    renderWithProviders(<App />, "/downloads");
    await screen.findByText("Урок 5");
    await userEvent.setup().type(screen.getByLabelText("Поиск"), "python");
    await waitFor(
      () => {
        const last = new URL(mediaCalls(fetchMock).at(-1)!.url).searchParams;
        expect(last.get("q")).toBe("python");
        expect(last.get("offset")).toBe("0");
      },
      { timeout: 3000 },
    );
  });

  it("«Смотреть» запрашивает ссылку и открывает плеер с этой ссылкой", async () => {
    const fetchMock = setup();
    renderWithProviders(<App />, "/downloads");
    await screen.findByText("Урок 5");
    const card = document.querySelector('[data-video="5"]') as HTMLElement;
    await userEvent.setup().click(within(card).getByRole("button", { name: "Смотреть" }));
    const player = await screen.findByTestId("player");
    expect(player).toHaveAttribute("src", "/s3/videos/5/video.mp4?X-Amz-Signature=abc");
    expect(calls(fetchMock).some((r) => path(r) === "/api/media/5/play")).toBe(true);
    expect(screen.getByRole("link", { name: "Скачать файл" })).toHaveAttribute("href", "/s3/videos/5/video.mp4?X-Amz-Signature=abc");
  });

  it("отказ сервера объясняется по-русски", async () => {
    setup(["viewer"], undefined, () => json({ code: "not_uploaded", detail: "x" }, 409));
    renderWithProviders(<App />, "/downloads");
    await screen.findByText("Урок 5");
    const card = document.querySelector('[data-video="5"]') as HTMLElement;
    await userEvent.setup().click(within(card).getByRole("button", { name: "Смотреть" }));
    expect(await screen.findByText(/лежит только на агенте/)).toBeInTheDocument();
    expect(screen.queryByTestId("player")).not.toBeInTheDocument();
  });

  it("если видео не играется, предлагает запросить ссылку заново", async () => {
    const fetchMock = setup();
    renderWithProviders(<App />, "/downloads");
    await screen.findByText("Урок 5");
    const card = document.querySelector('[data-video="5"]') as HTMLElement;
    await userEvent.setup().click(within(card).getByRole("button", { name: "Смотреть" }));
    const player = await screen.findByTestId("player");
    player.dispatchEvent(new Event("error"));
    const again = await screen.findByRole("button", { name: "Запросить ссылку заново" });
    const before = calls(fetchMock).filter((r) => path(r) === "/api/media/5/play").length;
    await userEvent.setup().click(again);
    await waitFor(() => {
      expect(calls(fetchMock).filter((r) => path(r) === "/api/media/5/play").length).toBe(before + 1);
    });
  });

  it("пустой список подсказывает, откуда возьмутся видео", async () => {
    setup(["viewer"], []);
    renderWithProviders(<App />, "/downloads");
    expect(await screen.findByText(/Скачанных видео пока нет/)).toBeInTheDocument();
  });

  it("в карточке показывается превью, у видео без превью значок", async () => {
    setup(["viewer"], [video(5), video(7, { thumbnail_url: null })]);
    renderWithProviders(<App />, "/downloads");
    await screen.findByText("Урок 5");
    const img = within(document.querySelector('[data-video="5"]') as HTMLElement).getByRole("img");
    expect(img).toHaveAttribute("src", "/s3/videos/5/thumb.jpg?X-Amz-Signature=t5");
    expect(img).toHaveAttribute("loading", "lazy");
    const bare = document.querySelector('[data-video="7"]') as HTMLElement;
    expect(within(bare).queryByRole("img")).not.toBeInTheDocument();
    expect(within(bare).getByTestId("preview-placeholder")).toBeInTheDocument();
  });

  it("если превью не загрузилось, остаётся значок", async () => {
    setup(["viewer"], [video(5)]);
    renderWithProviders(<App />, "/downloads");
    await screen.findByText("Урок 5");
    const card = document.querySelector('[data-video="5"]') as HTMLElement;
    card.querySelector("img")!.dispatchEvent(new Event("error"));
    expect(await within(card).findByTestId("preview-placeholder")).toBeInTheDocument();
  });

  it("клик по превью открывает плеер, у недоступного видео превью не кнопка", async () => {
    setup();
    renderWithProviders(<App />, "/downloads");
    await screen.findByText("Урок 5");
    await userEvent.setup().click(screen.getByRole("button", { name: "Смотреть: Урок 5" }));
    expect(await screen.findByTestId("player")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Смотреть: Видео 9" })).not.toBeInTheDocument();
  });
});
