import { afterEach, describe, expect, it, vi } from "vitest";

import { KEEP_ALIVE_INTERVAL_MS, startKeepAlive } from "./keepAlive";

let stop: (() => void) | null = null;
afterEach(() => stop?.());

function setup(refresh: () => Promise<unknown>) {
  let t = 1_000_000;
  stop = startKeepAlive(refresh, { now: () => t });
  return { advance: (ms: number) => (t += ms) };
}

const click = () => window.dispatchEvent(new Event("pointerdown"));

describe("продление сессии по действиям", () => {
  it("сразу после входа не продлевает", () => {
    const refresh = vi.fn().mockResolvedValue(undefined);
    setup(refresh);
    click();
    expect(refresh).not.toHaveBeenCalled();
  });

  it("после интервала первое же действие продлевает, потом не чаще раза в интервал", async () => {
    const refresh = vi.fn().mockResolvedValue(undefined);
    const { advance } = setup(refresh);
    advance(KEEP_ALIVE_INTERVAL_MS + 1);
    click();
    await Promise.resolve();
    click();
    window.dispatchEvent(new Event("keydown"));
    expect(refresh).toHaveBeenCalledTimes(1);
    advance(KEEP_ALIVE_INTERVAL_MS + 1);
    await Promise.resolve();
    click();
    expect(refresh).toHaveBeenCalledTimes(2);
  });

  it("не вышло: повторяет через полминуты, а не на каждый клик", async () => {
    const refresh = vi.fn().mockRejectedValueOnce(new Error("offline")).mockResolvedValue(undefined);
    const { advance } = setup(refresh);
    advance(KEEP_ALIVE_INTERVAL_MS + 1);
    click();
    await vi.waitFor(() => expect(refresh).toHaveBeenCalledTimes(1));
    await Promise.resolve();
    await Promise.resolve();
    click();
    expect(refresh).toHaveBeenCalledTimes(1);
    advance(30_001);
    click();
    expect(refresh).toHaveBeenCalledTimes(2);
  });

  it("после остановки на действия не реагирует", () => {
    const refresh = vi.fn().mockResolvedValue(undefined);
    const { advance } = setup(refresh);
    stop?.();
    advance(KEEP_ALIVE_INTERVAL_MS + 1);
    click();
    expect(refresh).not.toHaveBeenCalled();
  });
});
