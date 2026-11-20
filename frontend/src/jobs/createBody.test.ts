import { describe, expect, it } from "vitest";

import { EMPTY_FORM, buildCreateBody, validateCreate } from "./createBody";
import type { CreateFormValues } from "./createBody";

const form = (over: Partial<CreateFormValues> = {}): CreateFormValues => ({
  ...EMPTY_FORM,
  name: "Прогон",
  rangeEnd: "999",
  ...over,
});

describe("buildCreateBody", () => {
  it("минимальная форма даёт только нужное", () => {
    expect(buildCreateBody(form())).toEqual({
      name: "Прогон",
      range_start: 0,
      range_end: 999,
      chunk_size: 1000,
      limits: {},
      workers: [],
      autostart: false,
    });
  });

  it("«без конца» отправляет range_end null, даже если поле заполнено", () => {
    const body = buildCreateBody(form({ endless: true, rangeEnd: "5" }));
    expect(body.range_end).toBeNull();
  });

  it("лимиты и агенты переводятся в формат API, минуты в секунды", () => {
    const body = buildCreateBody(
      form({
        rps: "12,5",
        threads: "8",
        maxRuntimeMin: "30",
        maxIds: "5000",
        maxMissingInARow: "200",
        workers: { 1: "", 2: "16" },
        autostart: true,
      }),
    );
    expect(body.limits).toEqual({
      rps: 12.5,
      threads: 8,
      max_runtime_s: 1800,
      max_ids: 5000,
      max_missing_in_a_row: 200,
    });
    expect(body.workers).toEqual([
      { worker_id: 1, threads: null },
      { worker_id: 2, threads: 16 },
    ]);
    expect(body.autostart).toBe(true);
  });

  it("обрезает пробелы в названии", () => {
    expect(buildCreateBody(form({ name: "  X  " })).name).toBe("X");
  });
});

describe("validateCreate", () => {
  it("правильная форма без ошибок", () => {
    expect(validateCreate(form())).toEqual({});
    expect(validateCreate(form({ endless: true, rangeEnd: "" }))).toEqual({});
  });

  it("ловит пустое название, плохой диапазон и нечисловые поля", () => {
    const errors = validateCreate(
      form({ name: " ", rangeStart: "10", rangeEnd: "5", chunkSize: "0", rps: "abc", maxIds: "1.5" }),
    );
    expect(errors.name).toBeTruthy();
    expect(errors.rangeEnd).toBe("Конец не может быть меньше начала");
    expect(errors.chunkSize).toBeTruthy();
    expect(errors.rps).toBeTruthy();
    expect(errors.maxIds).toBeTruthy();
  });

  it("без конца и без «без конца» просит указать конец", () => {
    expect(validateCreate(form({ rangeEnd: "" })).rangeEnd).toBeTruthy();
  });

  it("проверяет потоки выбранного агента", () => {
    expect(validateCreate(form({ workers: { 3: "0" } }))["worker-3"]).toBeTruthy();
    expect(validateCreate(form({ workers: { 3: "" } }))["worker-3"]).toBeUndefined();
  });
});
