import { describe, expect, it } from "vitest";

import { closeMessage, encodeInput, encodeResize, parseServerEvent, terminalUrl } from "./protocol";

describe("протокол терминала", () => {
  it("ввод и размер кодируются как JSON сервера", () => {
    expect(JSON.parse(encodeInput("ls\r"))).toEqual({ t: "i", d: "ls\r" });
    expect(JSON.parse(encodeResize(120, 40))).toEqual({ t: "r", c: 120, r: 40 });
  });

  it("специальные символы в вводе не ломают кадр", () => {
    const text = 'echo "кавычки" \\ \u001b[A\n';
    expect(JSON.parse(encodeInput(text)).d).toBe(text);
  });

  it("итог сессии разбирается, мусор игнорируется", () => {
    expect(parseServerEvent('{"t":"x","reason":"idle_timeout"}')).toEqual({ kind: "closed", reason: "idle_timeout" });
    expect(parseServerEvent("not json")).toBeNull();
    expect(parseServerEvent('{"t":"x"}')).toBeNull();
    expect(parseServerEvent('{"t":"other","reason":"x"}')).toBeNull();
  });

  it("адрес берётся у самой страницы, wss для https", () => {
    expect(terminalUrl({ protocol: "https:", host: "localhost:8443" }, 7, 100, 30)).toBe(
      "wss://localhost:8443/api/servers/7/terminal?cols=100&rows=30",
    );
    expect(terminalUrl({ protocol: "http:", host: "localhost:5173" }, 7, 80, 24)).toMatch(/^ws:\/\/localhost:5173\//);
  });

  it("причины закрытия объяснены по-русски, неизвестная показана как есть", () => {
    expect(closeMessage("idle_timeout")).toContain("10 минут");
    expect(closeMessage("revoked")).toContain("прав");
    expect(closeMessage("weird")).toBe("Сессия закрыта (weird)");
  });
});
