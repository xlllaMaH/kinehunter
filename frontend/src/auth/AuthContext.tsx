import { useQueryClient } from "@tanstack/react-query";
import { notifications } from "@mantine/notifications";
import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from "react";
import type { ReactNode } from "react";

import { api, onUnauthorized, toApiError, unwrap } from "../api/client";
import { setCsrfToken } from "../api/csrf";
import type { components } from "../api/schema";
import { startKeepAlive } from "./keepAlive";
import { hasRole, highestRole } from "./roles";
import type { Role } from "./roles";

export type User = components["schemas"]["UserOut"];

type State =
  | { status: "loading" }
  | { status: "anon" }
  | { status: "error"; message: string }
  | { status: "user"; user: User };

interface AuthValue {
  state: State;
  user: User | null;
  role: Role | null;
  /** Хватает ли роли для показа кнопки. Сервер всё равно проверит права сам. */
  can: (min: Role) => boolean;
  login: (username: string, password: string) => Promise<void>;
  logout: () => Promise<void>;
  reload: () => void;
}

const AuthContext = createContext<AuthValue | null>(null);

export function AuthProvider({ children }: { children: ReactNode }) {
  const queryClient = useQueryClient();
  const [state, setState] = useState<State>({ status: "loading" });
  const wasUser = useRef(false);

  const setUser = useCallback((user: User) => {
    setCsrfToken(user.csrf_token);
    wasUser.current = true;
    setState({ status: "user", user });
  }, []);

  const setAnon = useCallback(() => {
    setCsrfToken(null);
    queryClient.clear();
    setState({ status: "anon" });
  }, [queryClient]);

  const fetchMe = useCallback(async () => {
    try {
      const { data, response, error } = await api.GET("/api/auth/me");
      if (response.ok && data) setUser(data);
      else if (response.status === 401) setAnon();
      else setState({ status: "error", message: toApiError(response.status, error).message });
    } catch {
      setState({ status: "error", message: "Нет связи с сервером" });
    }
  }, [setAnon, setUser]);

  // Начальное состояние уже «loading», поэтому при первой загрузке его не выставляем
  useEffect(() => {
    // запрос к серверу при старте: состояние ставится после ответа, а не синхронно
    // eslint-disable-next-line react-hooks/set-state-in-effect
    void fetchMe();
  }, [fetchMe]);

  // Пока человек работает, сессия продлевается (сервер ограничивает общую длину сессии)
  const signedIn = state.status === "user";
  useEffect(() => {
    if (!signedIn) return;
    return startKeepAlive(() => unwrap(api.POST("/api/auth/refresh")));
  }, [signedIn]);

  const reload = useCallback(() => {
    setState({ status: "loading" });
    void fetchMe();
  }, [fetchMe]);

  // Сессия кончилась посреди работы: возвращаемся на экран входа
  useEffect(() => {
    onUnauthorized(() => {
      if (wasUser.current) {
        notifications.show({ color: "yellow", message: "Сессия закончилась, войдите снова" });
      }
      wasUser.current = false;
      setAnon();
    });
    return () => onUnauthorized(null);
  }, [setAnon]);

  const login = useCallback(
    async (username: string, password: string) => {
      const user = await unwrap(api.POST("/api/auth/login", { body: { username, password } }));
      queryClient.clear();
      setUser(user);
    },
    [queryClient, setUser],
  );

  const logout = useCallback(async () => {
    try {
      await api.POST("/api/auth/logout");
    } finally {
      wasUser.current = false;
      setAnon();
    }
  }, [setAnon]);

  const value = useMemo<AuthValue>(() => {
    const user = state.status === "user" ? state.user : null;
    return {
      state,
      user,
      role: user ? highestRole(user.roles) : null,
      can: (min) => (user ? hasRole(user.roles, min) : false),
      login,
      logout,
      reload,
    };
  }, [state, login, logout, reload]);

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

export function useAuth(): AuthValue {
  const value = useContext(AuthContext);
  if (!value) throw new Error("useAuth нужно вызывать внутри AuthProvider");
  return value;
}
