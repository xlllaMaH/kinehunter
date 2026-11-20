import { describe, expect, it } from "vitest";

import {
  EMPTY_AUDIT_FILTERS,
  EMPTY_EVENT_FILTERS,
  buildAuditQuery,
  buildEventQuery,
  numberProblem,
  toIso,
} from "./queryBuild";

describe("toIso", () => {
  it("местное время превращается в ISO, пустое и мусор в undefined", () => {
    const iso = toIso("2026-11-17T10:30");
    expect(iso).toBe(new Date("2026-11-17T10:30").toISOString());
    expect(toIso("")).toBeUndefined();
    expect(toIso("не дата")).toBeUndefined();
  });
});

describe("buildEventQuery", () => {
  it("без фильтров только страница", () => {
    expect(buildEventQuery(EMPTY_EVENT_FILTERS, 2)).toEqual({ limit: 50, offset: 100 });
  });

  it("переводит поля в параметры API", () => {
    const q = buildEventQuery(
      {
        levels: ["error", "warning"],
        results: ["failure"],
        operation: " chunk.complete ",
        workerId: "3",
        chunkId: "12",
        externalId: "0",
        from: "2026-11-17T10:00",
        to: "",
      },
      0,
    );
    expect(q).toMatchObject({
      level: ["error", "warning"],
      result: ["failure"],
      operation: "chunk.complete",
      worker_id: 3,
      chunk_id: 12,
      external_id: 0,
    });
    expect(q.ts_from).toBe(new Date("2026-11-17T10:00").toISOString());
    expect("ts_to" in q).toBe(false);
  });

  it("нулевой агент и блок не отправляются (сервер требует больше нуля), нулевой id отправляется", () => {
    const q = buildEventQuery({ ...EMPTY_EVENT_FILTERS, workerId: "0", chunkId: "0", externalId: "0" }, 0);
    expect("worker_id" in q).toBe(false);
    expect("chunk_id" in q).toBe(false);
    expect(q.external_id).toBe(0);
  });

  it("неверные числа игнорируются", () => {
    const q = buildEventQuery({ ...EMPTY_EVENT_FILTERS, workerId: "x", externalId: "1.5" }, 0);
    expect(q).toEqual({ limit: 50, offset: 0 });
  });
});

describe("buildAuditQuery", () => {
  it("собирает логин, действие и результат", () => {
    expect(
      buildAuditQuery({ ...EMPTY_AUDIT_FILTERS, username: " Admin ", action: "job.stop", results: ["denied"] }, 1),
    ).toEqual({ limit: 50, offset: 50, username: "Admin", action: "job.stop", result: ["denied"] });
  });
});

describe("numberProblem", () => {
  it("пусто и число допустимы", () => {
    expect(numberProblem("")).toBeNull();
    expect(numberProblem("12")).toBeNull();
    expect(numberProblem("-3")).toBeTruthy();
  });
});
