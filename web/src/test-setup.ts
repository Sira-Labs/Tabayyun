import { cleanup } from "@testing-library/react";
import { afterEach, vi } from "vitest";
import { settleRouters } from "./__tests__/settle";

// jsdom has no layout: the router's scroll restoration calls window.scrollTo.
window.scrollTo = (() => undefined) as typeof window.scrollTo;

afterEach(async () => {
  await settleRouters();
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});
