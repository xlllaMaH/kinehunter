import { describe, expect, it } from "vitest";

import { actionsFor } from "./actions";

const names = (status: string) => actionsFor(status).map((a) => a.action);

describe("actionsFor", () => {
  it("идущему заданию доступны пауза и стоп, стоп с подтверждением", () => {
    expect(names("running")).toEqual(["pause", "stop"]);
    expect(actionsFor("running").find((a) => a.action === "stop")?.confirm).toBe(true);
  });

  it("на паузе можно продолжить или остановить", () => {
    expect(names("paused")).toEqual(["resume", "stop"]);
  });

  it("остановленное задание можно только продолжить", () => {
    expect(names("stopped")).toEqual(["resume"]);
  });

  it("у созданного есть запуск", () => {
    expect(names("created")).toEqual(["start"]);
  });

  it("у завершённых и переходных статусов кнопок нет", () => {
    for (const s of ["completed", "failed", "stopping", "validating", "wat"]) {
      expect(names(s)).toEqual([]);
    }
  });
});
