import { screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { App } from "./App";
import { renderWithProviders } from "./test/render";

describe("App", () => {
  it("показывает меню и заглушку выбранной страницы", () => {
    renderWithProviders(<App />, "/jobs");
    expect(screen.getByRole("link", { name: "Дашборд" })).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Задания" })).toBeInTheDocument();
  });

  it("на неизвестном адресе пишет, что страницы нет", () => {
    renderWithProviders(<App />, "/nope");
    expect(screen.getByText("Страница не найдена")).toBeInTheDocument();
  });
});
