import { vi } from "vitest";

/** `window.matchMedia` for a test: `phone` answers the layout's `(min-width: 48rem)` with no,
 * `standalone` the installed app's display mode with yes. jsdom has none of its own. */
export function stubMedia({ phone = false, standalone = false }: { phone?: boolean; standalone?: boolean } = {}) {
  vi.stubGlobal("matchMedia", (query: string) => ({
    media: query,
    matches: query.includes("min-width: 48rem") ? !phone : query.includes("display-mode: standalone") ? standalone : false,
    addEventListener: () => undefined,
    removeEventListener: () => undefined,
  }));
}

/** What Chromium hands the page when the app can be installed. */
export function installPrompt() {
  const prompt = vi.fn(async () => ({ outcome: "accepted" as const }));
  const event = Object.assign(new Event("beforeinstallprompt", { cancelable: true }), { prompt });
  return { event, prompt };
}
