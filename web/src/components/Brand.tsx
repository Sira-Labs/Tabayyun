import { PwaNotices } from "../pwa/Notices";
import { buttonClass } from "./buttonClass";

/** Logo and tagline; a link target is up to the caller. `compact` leaves the tagline out (the
 * phone header, spec 045). */
export function Brand({ compact = false }: { compact?: boolean }) {
  return (
    <span className="flex items-center gap-3">
      <img src="/favicon.svg" alt="" width="36" height="36" className="h-9 w-9 rounded-lg" />
      <span>
        <span className="block text-xl font-semibold tracking-tight">Tabayyun</span>
        {!compact && <span className="block text-xs text-slate-600 dark:text-slate-400">Verify time series before you act on them</span>}
      </span>
    </span>
  );
}

/** Page frame without navigation, for sign-in and "no access"; `wide` for the page of a share
 * link (spec 041), which holds a chart. The offline and update notices (spec 045) sit above. */
export function PlainFrame({ children, wide = false }: { children: React.ReactNode; wide?: boolean }) {
  return (
    <div className="min-h-dvh bg-slate-50 text-slate-900 dark:bg-slate-950 dark:text-slate-100">
      <PwaNotices />
      <main id="main" className={`mx-auto flex flex-col gap-6 px-4 ${wide ? "max-w-5xl py-6" : "max-w-md py-12"}`}>
        <Brand />
        {children}
      </main>
    </div>
  );
}

export { buttonClass };
