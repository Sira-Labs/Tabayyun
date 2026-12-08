import { useSyncExternalStore } from "react";

// Tailwind's `md` (48rem): below it the layout is the phone's (spec 045).
const QUERY = "(min-width: 48rem)";

function subscribe(listener: () => void) {
  if (typeof window.matchMedia !== "function") return () => undefined;
  const media = window.matchMedia(QUERY);
  media.addEventListener("change", listener);
  return () => media.removeEventListener("change", listener);
}

const snapshot = () => typeof window.matchMedia === "function" && !window.matchMedia(QUERY).matches;

/** Is the window narrower than `md`? Without `matchMedia` (tests) it is not. */
export function useIsPhone(): boolean {
  return useSyncExternalStore(subscribe, snapshot);
}
