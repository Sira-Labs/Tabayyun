// "Install app" (spec 045): Chromium hands the page a `beforeinstallprompt` event to keep and
// to prompt with later. Safari has no such event.
import { useSyncExternalStore } from "react";

/** The event Chromium fires when the app can be installed (not in TypeScript's DOM lib). */
export type InstallPromptEvent = Event & {
  prompt: () => Promise<unknown>;
  userChoice?: Promise<{ outcome: "accepted" | "dismissed" }>;
};

type Listener = () => void;

let held: InstallPromptEvent | null = null;
const listeners = new Set<Listener>();

function hold(event: InstallPromptEvent | null) {
  held = event;
  listeners.forEach((listener) => listener());
}

// The event can fire before React renders: listen from the module's first import.
if (typeof window !== "undefined") {
  window.addEventListener("beforeinstallprompt", (event) => {
    event.preventDefault(); // No banner of the browser's own; the button prompts.
    hold(event as InstallPromptEvent);
  });
  window.addEventListener("appinstalled", () => hold(null));
}

function subscribe(listener: Listener) {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

/** Does the page run as an installed app (its own window, or iOS's home-screen mode)? */
export function isStandalone(): boolean {
  if (typeof window === "undefined") return false;
  if ((navigator as Navigator & { standalone?: boolean }).standalone === true) return true;
  return typeof window.matchMedia === "function" && window.matchMedia("(display-mode: standalone)").matches;
}

/** `canInstall` while a prompt is held and the page is not the installed app; `install`
 * shows the browser's prompt, which can be used once. */
export function useInstall(): { canInstall: boolean; standalone: boolean; install: () => void } {
  const event = useSyncExternalStore(subscribe, () => held);
  const standalone = isStandalone();
  return {
    canInstall: event !== null && !standalone,
    standalone,
    install: () => {
      if (!event) return;
      hold(null);
      void event.prompt().catch(() => undefined);
    },
  };
}
