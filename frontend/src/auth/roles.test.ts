import { describe, expect, it } from "vitest";

import { hasRole, highestRole } from "./roles";

describe("roles", () => {
  it("старшая роль включает младшие", () => {
    expect(hasRole(["admin"], "operator")).toBe(true);
    expect(hasRole(["operator"], "viewer")).toBe(true);
    expect(hasRole(["viewer"], "operator")).toBe(false);
    expect(hasRole(["operator"], "admin")).toBe(false);
  });

  it("берёт старшую из нескольких ролей", () => {
    expect(highestRole(["viewer", "admin", "operator"])).toBe("admin");
  });

  it("неизвестные роли ничего не дают", () => {
    expect(highestRole(["root"])).toBeNull();
    expect(hasRole([], "viewer")).toBe(false);
  });
});
