import { describe, expect, it } from "vitest";

import { formatAgo, formatBytes, formatEta, formatInt, formatNumber, formatPercent } from "./format";

// Intl вставляет неразрывные пробелы: для сравнения приводим их к обычным
const plain = (s: string) => s.replace(/\s/g, " ");

describe("format", () => {
  it("числа с русским разделителем", () => {
    expect(plain(formatInt(1234567))).toBe("1 234 567");
    expect(formatNumber(12.34)).toBe("12,3");
    expect(formatPercent(45.678)).toBe("45,7%");
  });

  it("пустые значения дают тире", () => {
    expect(formatInt(null)).toBe("—");
    expect(formatBytes(undefined)).toBe("—");
    expect(formatEta(null)).toBe("—");
    expect(formatPercent(null)).toBe("—");
  });

  it("байты в подходящих единицах", () => {
    expect(formatBytes(0)).toBe("0 Б");
    expect(plain(formatBytes(1023))).toBe("1 023 Б");
    expect(formatBytes(1536)).toBe("1,5 КБ");
    expect(formatBytes(5 * 1024 ** 3)).toBe("5 ГБ");
  });

  it("ETA по порядку величины", () => {
    expect(formatEta(45)).toBe("45 с");
    expect(formatEta(200)).toBe("3 мин 20 с");
    expect(formatEta(7500)).toBe("2 ч 5 мин");
    expect(formatEta(100_800)).toBe("1 д 4 ч");
    // нелепо большие значения не печатаем цифрами и степенями
    expect(formatEta(7.49e50)).toBe("более 100 д");
    expect(formatEta(100 * 86400)).toBe("100 д 0 ч");
  });

  it("давность heartbeat", () => {
    const now = Date.parse("2026-11-17T12:00:30Z");
    expect(formatAgo("2026-11-17T12:00:25Z", now)).toBe("5 с назад");
    expect(formatAgo("2026-11-17T11:57:30Z", now)).toBe("3 мин назад");
    expect(formatAgo(null, now)).toBe("нет данных");
  });
});
