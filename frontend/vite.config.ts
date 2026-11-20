import react from "@vitejs/plugin-react";
import { defineConfig } from "vitest/config";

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
