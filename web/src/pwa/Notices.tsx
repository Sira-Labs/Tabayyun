import { useSyncExternalStore } from "react";
import { buttonClass } from "../components/buttonClass";
import { useInstall } from "./install";
import { applyUpdate, updateStore } from "./register";

function subscribeOnline(listener: () => void) {
  window.addEventListener("online", listener);
  window.addEventListener("offline", listener);
  return () => {
    window.removeEventListener("online", listener);
    window.removeEventListener("offline", listener);
  };
}

const noticeClass =
  "mx-auto flex max-w-5xl flex-wrap items-center justify-between gap-2 border-b px-4 py-2 text-sm";

/** Shown while the browser says it has no connection: nothing of a tenant is cached
 * (ADR-0024), so the pages below show their own error states. */
export function OfflineNotice() {
  const online = useSyncExternalStore(subscribeOnline, () => navigator.onLine);
  if (online) return null;
  return (
    <div className="bg-amber-50 text-amber-950 dark:bg-amber-950 dark:text-amber-100">
      <p role="status" className={`${noticeClass} border-amber-300 dark:border-amber-800`}>
        You are offline. Tabayyun shows data only with a connection.
      </p>
    </div>
  );
}

/** Shown while a new version waits: it takes over when the user says so, never under a form. */
export function UpdateNotice() {
  const ready = useSyncExternalStore(updateStore.subscribe, updateStore.ready);
  if (!ready) return null;
  return (
    <div className="bg-sky-50 text-sky-950 dark:bg-sky-950 dark:text-sky-100">
      <div role="status" className={`${noticeClass} border-sky-300 dark:border-sky-800`}>
        <span>A new version of Tabayyun is ready.</span>
        <button type="button" className={buttonClass} onClick={applyUpdate}>
          Reload
        </button>
      </div>
    </div>
  );
}

/** Both notices, above a page's content: in the app's layout and in the plain frame (sign-in,
 * the page of a share link). */
export function PwaNotices() {
  return (
    <>
      <OfflineNotice />
      <UpdateNotice />
    </>
  );
}

/** "Install app" while the browser holds an install prompt; nothing otherwise. */
export function InstallButton({ className = buttonClass, onDone }: { className?: string; onDone?: () => void }) {
  const { canInstall, install } = useInstall();
  if (!canInstall) return null;
  return (
    <button
      type="button"
      className={className}
      onClick={() => {
        install();
        onDone?.();
      }}
    >
      Install app
    </button>
  );
}

/** The account page's section: the button where the browser offers one, else how to add the
 * app to the home screen (Safari has no install prompt). Nothing in the installed app. */
export function InstallSection() {
  const { canInstall, standalone } = useInstall();
  if (standalone) return null;
  return (
    <section aria-labelledby="install-heading" className="space-y-2">
      <h2 id="install-heading" className="font-semibold">
        Install app
      </h2>
      {canInstall ? (
        <>
          <p className="text-sm text-slate-600 dark:text-slate-400">
            Tabayyun opens in its own window from your home screen or dock. It still needs a connection to show data.
          </p>
          <InstallButton />
        </>
      ) : (
        <p className="text-sm text-slate-600 dark:text-slate-400">
          This browser offers no install button here. In Safari on iPhone or iPad, open the Share menu and choose “Add
          to Home Screen”; in Safari on a Mac, choose File, then “Add to Dock”. In Chrome or Edge, look for “Install
          Tabayyun” in the browser’s menu.
        </p>
      )}
    </section>
  );
}
