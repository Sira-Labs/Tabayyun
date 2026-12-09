// Registration of the service worker and the state of a waiting update (spec 045).

type Listener = () => void;

let waiting: ServiceWorker | null = null;
let reloadAsked = false;
const listeners = new Set<Listener>();

function setWaiting(worker: ServiceWorker | null) {
  waiting = worker;
  listeners.forEach((listener) => listener());
}

/** For `useSyncExternalStore`: is a new version installed and waiting to take over? */
export const updateStore = {
  subscribe(listener: Listener) {
    listeners.add(listener);
    return () => listeners.delete(listener);
  },
  ready: () => waiting !== null,
};

/** Tell the waiting worker to take over; the page reloads once it controls it. */
export function applyUpdate() {
  if (!waiting) return;
  reloadAsked = true;
  waiting.postMessage({ type: "skip-waiting" });
}

/** Follow a registration: a worker that is installed while another controls the page is an
 * update. The first install claims the page too, which must not reload it. */
export function watchRegistration(
  registration: ServiceWorkerRegistration,
  container: ServiceWorkerContainer,
  reload: () => void = () => window.location.reload(),
) {
  const follow = (worker: ServiceWorker | null) => {
    worker?.addEventListener("statechange", () => {
      if (worker.state === "installed" && container.controller) setWaiting(worker);
    });
  };
  if (registration.waiting && container.controller) setWaiting(registration.waiting);
  // A worker that is already installing when the page starts to watch (another tab found
  // the update first): its `updatefound` is over, its `installed` is still to come.
  follow(registration.installing);
  registration.addEventListener("updatefound", () => follow(registration.installing));
  container.addEventListener("controllerchange", () => {
    setWaiting(null);
    if (!reloadAsked) return;
    reloadAsked = false;
    reload();
  });
}

/** Register `/sw.js`: production builds only, after `load`, where the browser has service
 * workers. In development and without support the app runs as it did before. */
export function registerServiceWorker() {
  if (!import.meta.env.PROD || !("serviceWorker" in navigator)) return;
  const container = navigator.serviceWorker;
  const start = () => {
    container
      .register("/sw.js", { scope: "/" })
      .then((registration) => {
        watchRegistration(registration, container);
        // A tab that stays open for days asks for a new version when it is looked at again.
        document.addEventListener("visibilitychange", () => {
          if (document.visibilityState === "visible") void registration.update().catch(() => undefined);
        });
      })
      .catch(() => undefined); // No worker (private mode, blocked): the app works without one.
  };
  if (document.readyState === "complete") start();
  else window.addEventListener("load", start, { once: true });
}
