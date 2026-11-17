import { act, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { json, mockFetch } from "../test/fetchMock";
import { FakeEventSource, sampleSnapshot } from "../test/fakeEventSource";
import {
  FORCE_REOPEN_AFTER_MS,
  REOPEN_AFTER_MS,
  STALE_AFTER_MS,
  StreamProvider,
  useStream,
} from "./StreamContext";
import { parseSnapshot } from "./types";

function Probe() {
  const { status, snapshot } = useStream();
  return (
    <div>
      <span data-testid="status">{status}</span>
      <span data-testid="jobs">{snapshot ? snapshot.jobs.length : "none"}</span>
    </div>
  );
}

const status = () => screen.getByTestId("status").textContent;

describe("useStream", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    FakeEventSource.install();
  });
  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  function mount() {
    return render(
      <StreamProvider>
        <Probe />
      </StreamProvider>,
    );
  }

  it("открывает один поток /api/stream и сначала показывает «connecting»", () => {
    mount();
    expect(FakeEventSource.instances).toHaveLength(1);
    expect(FakeEventSource.last.url).toBe("/api/stream");
    expect(status()).toBe("connecting");
  });

  it("после снимка становится «live» и отдаёт данные как есть", () => {
    mount();
    act(() => FakeEventSource.last.emit("snapshot", sampleSnapshot({ jobs: [{ id: 1 }] })));
    expect(status()).toBe("live");
    expect(screen.getByTestId("jobs")).toHaveTextContent("1");
  });

  it("мусорное сообщение игнорируется", () => {
    mount();
    act(() => FakeEventSource.last.emit("snapshot", "{not json"));
    act(() => FakeEventSource.last.emit("snapshot", { hello: "world" }));
    expect(status()).toBe("connecting");
    expect(screen.getByTestId("jobs")).toHaveTextContent("none");
  });

  it("без новых снимков дольше порога становится «stale», новый снимок возвращает «live»", () => {
    mount();
    act(() => FakeEventSource.last.emit("snapshot", sampleSnapshot()));
    act(() => void vi.advanceTimersByTime(STALE_AFTER_MS + 2500));
    expect(status()).toBe("stale");
    act(() => FakeEventSource.last.emit("snapshot", sampleSnapshot()));
    expect(status()).toBe("live");
  });

  it("при обрыве показывает «offline», старые цифры остаются, после снимка снова «live»", () => {
    mockFetch(() => json({ code: "x", detail: "x" }, 500));
    mount();
    const first = FakeEventSource.last;
    act(() => first.emit("snapshot", sampleSnapshot({ jobs: [{ id: 1 }] })));
    act(() => first.fail(false)); // браузер сам переподключится
    expect(status()).toBe("offline");
    expect(screen.getByTestId("jobs")).toHaveTextContent("1");
    expect(FakeEventSource.instances).toHaveLength(1);
    act(() => first.emit("snapshot", sampleSnapshot()));
    expect(status()).toBe("live");
  });

  it("если браузер закрыл поток насовсем, открывает новый через паузу", () => {
    mockFetch(() => json({ code: "x", detail: "x" }, 503));
    mount();
    act(() => FakeEventSource.last.fail(true));
    expect(status()).toBe("offline");
    expect(FakeEventSource.instances).toHaveLength(1);
    act(() => void vi.advanceTimersByTime(REOPEN_AFTER_MS + 100));
    expect(FakeEventSource.instances).toHaveLength(2);
  });

  it("если поток молча завис, открывает его заново", () => {
    mount();
    const first = FakeEventSource.last;
    act(() => first.emit("snapshot", sampleSnapshot()));
    act(() => void vi.advanceTimersByTime(FORCE_REOPEN_AFTER_MS + 2500));
    expect(first.closed).toBe(true);
    expect(FakeEventSource.instances.length).toBeGreaterThanOrEqual(2);
    act(() => FakeEventSource.last.emit("snapshot", sampleSnapshot()));
    expect(status()).toBe("live");
  });

  it("при обрыве проверяет сессию, а не чаще раза в 10 секунд", async () => {
    const fetchMock = mockFetch(() => json({ code: "x", detail: "x" }, 500));
    mount();
    act(() => FakeEventSource.last.fail(false));
    act(() => FakeEventSource.last.fail(false));
    await act(async () => void (await vi.advanceTimersByTimeAsync(0)));
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(new URL((fetchMock.mock.calls[0]![0] as Request).url).pathname).toBe("/api/auth/me");
  });

  it("при размонтировании закрывает поток", () => {
    const view = mount();
    const es = FakeEventSource.last;
    view.unmount();
    expect(es.closed).toBe(true);
  });
});

describe("parseSnapshot", () => {
  it("принимает полный снимок и отвергает неполный", () => {
    expect(parseSnapshot(JSON.stringify(sampleSnapshot()))).not.toBeNull();
    expect(parseSnapshot(JSON.stringify({ ts: 1, jobs: [] }))).toBeNull();
    expect(parseSnapshot("null")).toBeNull();
  });
});
