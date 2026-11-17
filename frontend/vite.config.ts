import react from "@vitejs/plugin-react";
import { defineConfig } from "vitest/config";

// Dev-режим: страница на http://localhost:5173, а /api идёт через прокси на настоящий стенд.
// Браузер видит один origin, поэтому cookie и CSRF работают как в проде, CORS не нужен.
// secure: false, потому что у стенда самоподписанный сертификат.
const proxy = { target: "https://localhost:8443", changeOrigin: false, secure: false };

export default defineConfig({
  plugins: [react()],
  server: {
    port: 5173,
    proxy: { "/api": proxy, "/openapi.json": proxy },
  },
  test: {
    environment: "jsdom",
    setupFiles: ["./src/test/setup.ts"],
    globals: false,
    css: false,
  },
});
