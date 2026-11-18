import { FitAddon } from "@xterm/addon-fit";
import { Terminal } from "@xterm/xterm";
import "@xterm/xterm/css/xterm.css";
import { useEffect, useRef } from "react";

import { closeMessage, encodeInput, encodeResize, parseServerEvent, terminalUrl } from "./protocol";

export type TerminalState = "connecting" | "open" | "closed";

interface Props {
  serverId: number;
  /** Меняется при каждом «Подключить»: новое значение открывает новую сессию. */
  session: number;
  onState: (state: TerminalState, message?: string) => void;
}

/** Окно терминала: xterm.js, а за ним WebSocket к координатору. Ключей в браузере нет. */
export function TerminalView({ serverId, session, onState }: Props) {
  const host = useRef<HTMLDivElement>(null);
  // Обработчик меняется при каждом рендере, а сессию из-за него перезапускать нельзя
  const report = useRef(onState);
  useEffect(() => {
    report.current = onState;
  });

  useEffect(() => {
    const el = host.current;
    if (!el) return;
    const term = new Terminal({
      cursorBlink: true,
      fontFamily: "ui-monospace, Menlo, Consolas, monospace",
      fontSize: 14,
      scrollback: 5000,
      theme: { background: "#0b0e14", foreground: "#d8dee9" },
    });
    const fit = new FitAddon();
    term.loadAddon(fit);
    term.open(el);
    try {
      fit.fit();
    } catch {
      // нулевой размер (скрытая вкладка или тест): подберётся при первом изменении окна
    }
    report.current("connecting");

    const socket = new WebSocket(terminalUrl(window.location, serverId, term.cols, term.rows));
    socket.binaryType = "arraybuffer";
    let finished = false;
    const finish = (message: string) => {
      if (finished) return;
      finished = true;
      term.write(`\r\n\x1b[33m[${message}]\x1b[0m\r\n`);
      report.current("closed", message);
    };

    socket.onopen = () => {
      report.current("open");
      term.focus();
    };
    socket.onmessage = (event: MessageEvent<ArrayBuffer | string>) => {
      if (typeof event.data === "string") {
        const parsed = parseServerEvent(event.data);
        if (parsed) finish(closeMessage(parsed.reason));
      } else {
        term.write(new Uint8Array(event.data));
      }
    };
    socket.onclose = () => finish("Соединение закрыто");
    socket.onerror = () => finish("Не удалось подключиться");

    const input = term.onData((data) => {
      if (socket.readyState === WebSocket.OPEN) socket.send(encodeInput(data));
    });
    const sendSize = () => {
      try {
        fit.fit();
      } catch {
        return;
      }
      if (socket.readyState === WebSocket.OPEN) socket.send(encodeResize(term.cols, term.rows));
    };
    const observer = new ResizeObserver(sendSize);
    observer.observe(el);

    return () => {
      observer.disconnect();
      input.dispose();
      finished = true; // закрытие по уходу со страницы не нужно показывать
      socket.close();
      term.dispose();
    };
  }, [serverId, session]);

  return <div ref={host} data-testid="terminal" style={{ height: "65vh", background: "#0b0e14", padding: 8 }} />;
}
