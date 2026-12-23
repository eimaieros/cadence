import { fileURLToPath } from "node:url";
import { defineConfig } from "vitest/config";

export default defineConfig({
  oxc: { jsx: { runtime: "automatic" } },
  resolve: {
    alias: { "@": fileURLToPath(new URL(".", import.meta.url)) },
  },
  test: {
    // The files that need a page ask for one: `@vitest-environment jsdom`.
    environment: "node",
    setupFiles: ["./vitest.setup.ts"],
  },
});
