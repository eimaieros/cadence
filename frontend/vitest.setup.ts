import "@testing-library/jest-dom/vitest";
import { afterEach } from "vitest";

// Or the next test finds what this one left on the page.
afterEach(async () => {
  if (typeof document === "undefined") return;
  const { cleanup } = await import("@testing-library/react");
  cleanup();
});
