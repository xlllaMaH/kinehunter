import { describe, expect, it } from "vitest";

import { EMPTY_FILTERS, buildItemQuery, csvHref, idProblem } from "./filters";

describe("buildItemQuery", () => {
  it("без фильтров только страница", () => {
    expect(buildItemQuery(EMPTY_FILTERS, 0)).toEqual({ limit: 50, offset: 0 });
    expect(buildItemQuery(EMPTY_FILTERS, 3)).toEqual({ limit: 50, offset: 150 });
  });

  it("переводит поля в параметры API", () => {
    const q = buildItemQuery(
      { statuses: ["failed", "forbidden"], idFrom: "10", idTo: " 99 ", title: "  Урок " },
      1,
    );
    expect(q).toEqual({
      limit: 50,
      offset: 50,
      status: ["failed", "forbidden"],
      id_from: 10,
      id_to: 99,
      title: "Урок",
    });
  });

  it("неверные числа не отправляет", () => {
    const q = buildItemQuery({ ...EMPTY_FILTERS, idFrom: "abc", idTo: "1.5" }, 0);
    expect(q).toEqual({ limit: 50, offset: 0 });
  });
});

describe("idProblem", () => {
  it("пусто и число допустимы, остальное нет", () => {
    expect(idProblem("")).toBeNull();
    expect(idProblem(" 12 ")).toBeNull();
    expect(idProblem("-1")).toBeTruthy();
    expect(idProblem("x")).toBeTruthy();
  });
});

describe("csvHref", () => {
  it("те же фильтры, но без страницы", () => {
    const href = csvHref(7, { statuses: ["failed", "found"], idFrom: "5", idTo: "", title: "a b" });
    const url = new URL(href, "http://x");
    expect(url.pathname).toBe("/api/jobs/7/items");
    expect(url.searchParams.get("format")).toBe("csv");
    expect(url.searchParams.getAll("status")).toEqual(["failed", "found"]);
    expect(url.searchParams.get("id_from")).toBe("5");
    expect(url.searchParams.has("id_to")).toBe(false);
    expect(url.searchParams.get("title")).toBe("a b");
    expect(url.searchParams.has("limit")).toBe(false);
    expect(url.searchParams.has("offset")).toBe(false);
  });

  it("без фильтров только формат", () => {
    expect(csvHref(3, EMPTY_FILTERS)).toBe("/api/jobs/3/items?format=csv");
  });
});
