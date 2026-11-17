import { vi } from "vitest";

/** Поддельный EventSource: тест сам «присылает» сообщения и обрывает соединение. */
export class FakeEventSource {
  static instances: FakeEventSource[] = [];
  static readonly CONNECTING = 0;
  static readonly OPEN = 1;
  static readonly CLOSED = 2;

  readyState = FakeEventSource.CONNECTING;
  onopen: (() => void) | null = null;
  onerror: (() => void) | null = null;
  closed = false;
  private listeners = new Map<string, ((event: MessageEvent<string>) => void)[]>();

  constructor(readonly url: string) {
    FakeEventSource.instances.push(this);
  }

  addEventListener(type: string, fn: (event: MessageEvent<string>) => void) {
    this.listeners.set(type, [...(this.listeners.get(type) ?? []), fn]);
  }

  close() {
    this.closed = true;
    this.readyState = FakeEventSource.CLOSED;
  }

  // --- управление из теста ---
  open() {
    this.readyState = FakeEventSource.OPEN;
    this.onopen?.();
  }

  emit(type: string, data: unknown) {
    const event = new MessageEvent(type, { data: typeof data === "string" ? data : JSON.stringify(data) });
    this.listeners.get(type)?.forEach((fn) => fn(event));
  }

  /** Обрыв: browserCloses=true значит, что браузер закрыл поток насовсем (ответ не 200). */
  fail(browserCloses: boolean) {
    this.readyState = browserCloses ? FakeEventSource.CLOSED : FakeEventSource.CONNECTING;
    this.onerror?.();
  }

  static install() {
    FakeEventSource.instances = [];
    vi.stubGlobal("EventSource", FakeEventSource);
  }

  static get last(): FakeEventSource {
    return FakeEventSource.instances[FakeEventSource.instances.length - 1]!;
  }
}

export function sampleSnapshot(overrides: Record<string, unknown> = {}) {
  return {
    ts: 1_700_000_000,
    jobs: [],
    workers: [],
    totals: { ids_per_s: 0, bytes_per_s: 0, workers_online: 0, jobs_running: 0 },
    ...overrides,
  };
}
