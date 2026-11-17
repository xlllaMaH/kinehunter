import { describe, expect, it } from "vitest";

import { buildLimitsPatch, limitsToValues, validateLimits } from "./limitsPatch";

describe("limitsPatch", () => {
  it("значения формы из лимитов задания, секунды в минуты", () => {
    expect(limitsToValues({ rps: 20, max_runtime_s: 1800 })).toEqual({
      rps: "20",
      threads: "",
      maxRuntimeMin: "30",
      maxIds: "",
      maxMissingInARow: "",
    });
  });

  it("без изменений патч пустой", () => {
    const limits = { rps: 20, max_runtime_s: 1800 };
    expect(buildLimitsPatch(limits, limitsToValues(limits))).toEqual({});
  });

  it("отправляет только изменённое", () => {
    const limits = { rps: 20, threads: 8 };
    const values = { ...limitsToValues(limits), rps: "35", maxIds: "1000" };
    expect(buildLimitsPatch(limits, values)).toEqual({ rps: 35, max_ids: 1000 });
  });

  it("очищенное поле снимает ограничение (null)", () => {
    const limits = { rps: 20, max_runtime_s: 600 };
    const values = { ...limitsToValues(limits), rps: "", maxRuntimeMin: "" };
    expect(buildLimitsPatch(limits, values)).toEqual({ rps: null, max_runtime_s: null });
  });

  it("проверяет числа", () => {
    const base = limitsToValues({});
    expect(validateLimits({ ...base, rps: "-1" }).rps).toBeTruthy();
    expect(validateLimits({ ...base, threads: "2.5" }).threads).toBeTruthy();
    expect(validateLimits({ ...base, maxIds: "10" })).toEqual({});
  });
});
