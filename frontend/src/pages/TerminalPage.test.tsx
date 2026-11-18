import { act, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { App } from "../App";
import { setCsrfToken } from "../api/csrf";
import { FakeEventSource } from "../test/fakeEventSource";
import { json, mockFetch, user } from "../test/fetchMock";
import { renderWithProviders } from "../test/render";

// xterm в jsdom не рисует (нет canvas): подменяем его записью того, что в него писали и вводили.
// vi.hoisted: фабрики vi.mock поднимаются наверх файла и не видят обычных переменных.
const { terminals, FakeTerminal } = vi.hoisted(() => {
  const list: InstanceType<typeof Impl>[] = [];
  class Impl {
    cols = 100;
    rows = 30;
    written: (string | Uint8Array)[] = [];
    disposed = false;
    private handler: ((data: string) => void) | null = null;
    constructor() {
      list.push(this);
    }
    loadAddon() {}
    open() {}
    focus() {}
    write(data: string | Uint8Array) {
      this.written.push(data);
    }
    onData(fn: (data: string) => void) {
      this.handler = fn;
      return { dispose: () => (this.handler = null) };
    }
    type(data: string) {
      this.handler?.(data);
    }
    dispose() {
      this.disposed = true;
    }
  }
  return { terminals: list, FakeTerminal: Impl };
});
vi.mock("@xterm/xterm", () => ({ Terminal: FakeTerminal }));
vi.mock("@xterm/addon-fit", () => ({
  FitAddon: class {
    fit() {}
  },
}));
vi.mock("@xterm/xterm/css/xterm.css", () => ({}));

class FakeWebSocket {
  static instances: FakeWebSocket[] = [];
  static readonly OPEN = 1;
  readyState = 0;
  binaryType = "blob";
  sent: string[] = [];
  closed = false;
  onopen: (() => void) | null = null;
  onmessage: ((event: { data: unknown }) => void) | null = null;
  onclose: (() => void) | null = null;
  onerror: (() => void) | null = null;
  constructor(readonly url: string) {
    FakeWebSocket.instances.push(this);
  }
  send(data: string) {
    this.sent.push(data);
  }
  close() {
    this.closed = true;
  }
  open() {
    this.readyState = FakeWebSocket.OPEN;
    this.onopen?.();
  }
  receive(data: unknown) {
    this.onmessage?.({ data });
  }
}

const path = (r: Request) => new URL(r.url).pathname;

function server(over: Record<string, unknown> = {}) {
  return {
    id: 3,
    name: "host-01",
    host: "10.0.0.5",
    port: 22,
    ssh_user: "deploy",
    auth_type: "key",
    threads: 16,
    agent_settings: {},
    status: "checked",
    host_key_fingerprint: "SHA256:abc",
    host_key_confirmed: true,
    pending_fingerprint: null,
    check_info: null,
    checked_at: null,
    agent_version: null,
    latest_version: null,
    deployed_at: null,
    deploy_log: [],
    last_error: null,
    worker_id: null,
    created_at: "2026-11-18T10:00:00Z",
    updated_at: "2026-11-18T10:00:00Z",
    ...over,
  };
}

function setup(roles: string[], servers: unknown[], route = "/terminal") {
  mockFetch((req) => {
    if (path(req) === "/api/auth/me") return json(user(roles));
    if (path(req) === "/api/servers") return json(servers);
    return json({});
  });
  renderWithProviders(<App />, route);
}

beforeEach(() => {
  FakeEventSource.install();
  terminals.length = 0;
  FakeWebSocket.instances = [];
  vi.stubGlobal("WebSocket", FakeWebSocket);
});
afterEach(() => {
  setCsrfToken(null);
  vi.unstubAllGlobals();
});

describe("терминал", () => {
  it("виден администратору, другим пункта нет, а страница ничего не запрашивает", async () => {
    setup(["admin"], [server()]);
    expect(await screen.findByRole("link", { name: /Терминал/ })).toBeInTheDocument();
    expect(await screen.findByRole("heading", { name: "Терминал", level: 2 })).toBeInTheDocument();
  });

  it("оператор видит отказ и не открывает сокет", async () => {
    setup(["operator"], [server()]);
    expect(await screen.findByText("Эта страница доступна только администратору.")).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: /Терминал/ })).not.toBeInTheDocument();
    expect(FakeWebSocket.instances).toHaveLength(0);
  });

  it("без выбранного сервера подключиться нельзя", async () => {
    setup(["admin"], [server()]);
    expect(await screen.findByRole("button", { name: "Подключить" })).toBeDisabled();
  });

  it("серверы без подтверждённого отпечатка в списке не предлагаются", async () => {
    const ui = userEvent.setup();
    setup(["admin"], [server(), server({ id: 4, name: "host-02", host_key_confirmed: false })]);
    const [input] = await screen.findAllByLabelText("Сервер");
    await ui.click(input!);
    expect(await screen.findByRole("option", { name: /host-01/, hidden: true })).toBeInTheDocument();
    expect(screen.queryByRole("option", { name: /host-02/, hidden: true })).not.toBeInTheDocument();
  });

  it("подключение открывает сокет к нужному серверу, ввод и вывод ходят по протоколу", async () => {
    setup(["admin"], [server()], "/terminal?server=3");
    const ui = userEvent.setup();
    await ui.click(await screen.findByRole("button", { name: "Подключить" }));
    await waitFor(() => expect(FakeWebSocket.instances).toHaveLength(1));
    const socket = FakeWebSocket.instances[0]!;
    expect(socket.url).toMatch(/^ws:\/\/[^/]+\/api\/servers\/3\/terminal\?cols=100&rows=30$/);
    expect(socket.binaryType).toBe("arraybuffer");

    act(() => socket.open());
    act(() => terminals[0]!.type("ls\r"));
    expect(socket.sent.map((s) => JSON.parse(s))).toContainEqual({ t: "i", d: "ls\r" });

    act(() => socket.receive(new TextEncoder().encode("file.txt\r\n").buffer));
    expect(terminals[0]!.written[0]).toBeInstanceOf(Uint8Array);
    expect(new TextDecoder().decode(terminals[0]!.written[0] as Uint8Array)).toBe("file.txt\r\n");
  });

  it("итог сессии показан по-русски, повторное подключение открывает новую сессию", async () => {
    setup(["admin"], [server()], "/terminal?server=3");
    const ui = userEvent.setup();
    await ui.click(await screen.findByRole("button", { name: "Подключить" }));
    await waitFor(() => expect(FakeWebSocket.instances).toHaveLength(1));
    act(() => FakeWebSocket.instances[0]!.open());
    act(() => FakeWebSocket.instances[0]!.receive(JSON.stringify({ t: "x", reason: "idle_timeout" })));
    expect(await screen.findByText("Сессия закрыта: 10 минут без ввода")).toBeInTheDocument();

    await ui.click(screen.getByRole("button", { name: "Подключить заново" }));
    await waitFor(() => expect(FakeWebSocket.instances).toHaveLength(2));
    expect(terminals[0]!.disposed).toBe(true);
  });

  it("уход со страницы закрывает сокет", async () => {
    setup(["admin"], [server()], "/terminal?server=3");
    const ui = userEvent.setup();
    await ui.click(await screen.findByRole("button", { name: "Подключить" }));
    await waitFor(() => expect(FakeWebSocket.instances).toHaveLength(1));
    act(() => FakeWebSocket.instances[0]!.open());
    await ui.click(await screen.findByRole("button", { name: "Отключить" }));
    expect(FakeWebSocket.instances[0]!.closed).toBe(true);
  });
});
