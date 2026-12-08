import { vi } from "vitest";

/** `window.matchMedia` for a test: `phone` answers the layout's `(min-width: 48rem)` with no,
 * `standalone` the installed app's display mode with yes. jsdom has none of its own. The
 * function returned resizes the window: it changes `phone` and tells who listens. */
export function stubMedia({ phone = false, standalone = false }: { phone?: boolean; standalone?: boolean } = {}) {
  let isPhone = phone;
  const listeners = new Set<() => void>();
  vi.stubGlobal("matchMedia", (query: string) => ({
    media: query,
    get matches() {
      return query.includes("min-width: 48rem") ? !isPhone : query.includes("display-mode: standalone") ? standalone : false;
    },
    addEventListener: (_: string, listener: () => void) => void listeners.add(listener),
    removeEventListener: (_: string, listener: () => void) => void listeners.delete(listener),
  }));
  return (next: boolean) => {
    isPhone = next;
    listeners.forEach((listener) => listener());
  };
}

/** What Chromium hands the page when the app can be installed. */
export function installPrompt() {
  const prompt = vi.fn(async () => ({ outcome: "accepted" as const }));
  const event = Object.assign(new Event("beforeinstallprompt", { cancelable: true }), { prompt });
  return { event, prompt };
}
