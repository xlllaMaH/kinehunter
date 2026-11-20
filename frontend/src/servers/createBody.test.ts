import { describe, expect, it } from "vitest";

import { EMPTY_SERVER_FORM, buildServerBody, validateServer } from "./createBody";
import type { ServerFormValues } from "./createBody";

const base: ServerFormValues = {
  ...EMPTY_SERVER_FORM,
  name: "worker-04",
  host: "203.0.113.10",
  sshUser: "deploy",
  privateKey: "-----BEGIN OPENSSH PRIVATE KEY-----\nabc\n-----END OPENSSH PRIVATE KEY-----",
};

describe("форма «Добавить сервер»", () => {
  it("заполненная форма проходит проверку", () => {
    expect(validateServer(base)).toEqual({});
  });

  it.each([
    [{ name: "плохое имя" }, "name"],
    [{ name: "" }, "name"],
    [{ host: "bad host" }, "host"],
    [{ host: "" }, "host"],
    [{ port: "70000" }, "port"],
    [{ port: "ssh" }, "port"],
    [{ sshUser: "root; id" }, "sshUser"],
    [{ threads: "0" }, "threads"],
    [{ privateKey: "  " }, "privateKey"],
    [{ authType: "password" as const, password: "" }, "password"],
    [{ targetBaseUrl: "ftp://x" }, "targetBaseUrl"],
    [{ maxHeight: "100" }, "maxHeight"],
    [{ storageLimitMb: "-5" }, "storageLimitMb"],
  ])("находит ошибку: %j", (over, field) => {
    expect(validateServer({ ...base, ...over })).toHaveProperty(field);
  });

  it("в запросе с ключом нет пароля, а парольная фраза только если введена", () => {
    const body = buildServerBody(base);
    expect(body).toMatchObject({ name: "worker-04", port: 22, threads: 16, auth_type: "key" });
    expect(body.private_key).toContain("OPENSSH");
    expect(body).not.toHaveProperty("password");
    expect(body).not.toHaveProperty("passphrase");
    expect(buildServerBody({ ...base, passphrase: "фраза" }).passphrase).toBe("фраза");
  });

  it("в запросе с паролем нет ключа", () => {
    const body = buildServerBody({ ...base, authType: "password", password: "p@ss", privateKey: "осталось от ключа" });
    expect(body.password).toBe("p@ss");
    expect(body).not.toHaveProperty("private_key");
  });

  it("настройки агента попадают в запрос только заполненные, числа числами", () => {
    expect(buildServerBody(base).agent_settings).toEqual({});
    const body = buildServerBody({
      ...base,
      targetBaseUrl: " https://kinescope.io ",
      allowedHosts: "kinescope.io,*.kinescopecdn.net",
      maxHeight: "144",
      storageLimitMb: "51200",
      minFreeMb: "5000",
    });
    expect(body.agent_settings).toEqual({
      TARGET_BASE_URL: "https://kinescope.io",
      ALLOWED_TARGET_HOSTS: "kinescope.io,*.kinescopecdn.net",
      DOWNLOAD_MAX_HEIGHT: 144,
      STORAGE_LIMIT_MB: 51200,
      MIN_FREE_SPACE_MB: 5000,
    });
  });
});
