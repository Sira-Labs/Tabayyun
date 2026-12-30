import { Link } from "@tanstack/react-router";
import { useEffect, useRef, type KeyboardEvent, type ReactNode, type RefObject } from "react";
import { InstallButton } from "../pwa/Notices";
import { tabStops } from "./findings/Dialog";

/** The id the `Menu` and `More` buttons name in `aria-controls`. */
export const MENU_ID = "app-menu";

/** Every destination of the desktop navigation, in its order; the menu lists them all. */
export const DESTINATIONS = [
  { to: "/", label: "Overview", exact: true },
  { to: "/runs", label: "Runs", exact: true },
  { to: "/runs/new", label: "New run" },
  { to: "/findings", label: "Findings" },
  { to: "/series", label: "Series" },
  { to: "/compare", label: "Compare" },
  { to: "/explorer", label: "Explorer" },
  { to: "/sources", label: "Sources" },
  { to: "/suites", label: "Suites" },
  { to: "/asset-types", label: "Asset types" },
  { to: "/alerts", label: "Alerts" },
  { to: "/reports", label: "Reports" },
  { to: "/shared", label: "Shared with me" },
  { to: "/admin", label: "Admin", admin: true },
  { to: "/settings/account", label: "Account" },
] as const;

const menuButton =
  "flex min-h-11 items-center rounded px-3 py-2 text-left text-base font-medium text-slate-700 hover:bg-slate-200 dark:text-slate-300 dark:hover:bg-slate-800";
const itemClass = `${menuButton} w-full`;
const itemActive = "bg-slate-200 text-slate-900 dark:bg-slate-800 dark:text-white";

/** The phone's menu (spec 045): every destination, the account, sign-out and "Install app".
 * A modal panel as the dialogs are: focus moves in and returns to the button that opened it
 * (`returnTo`, which the layout sets at the click),
 * Tab stays inside, Escape or a tap beside it closes it. The layout closes it on navigation. */
export function Menu({
  isAdmin,
  who,
  returnTo,
  onClose,
  onSignOut,
  signOutName,
}: {
  isAdmin: boolean;
  who: ReactNode;
  /** The button the menu was opened with; focus goes back to it on close. */
  returnTo: RefObject<HTMLElement | null>;
  onClose: () => void;
  /** Absent where there is no sign-out (dev mode). */
  onSignOut?: () => void;
  signOutName?: string;
}) {
  const box = useRef<HTMLDivElement>(null);

  useEffect(() => {
    // The button that opened it, as the layout recorded it at the click, before this ran.
    const opener = returnTo.current;
    const node = box.current;
    (tabStops(node)[0] ?? node)?.focus();
    return () => opener?.focus();
  }, [returnTo]);

  const onKeyDown = (e: KeyboardEvent<HTMLDivElement>) => {
    if (e.key === "Escape") {
      e.stopPropagation();
      onClose();
      return;
    }
    if (e.key !== "Tab") return;
    const items = tabStops(box.current);
    const first = items[0];
    const last = items[items.length - 1];
    if (!first || !last) return;
    if (e.shiftKey && (document.activeElement === first || document.activeElement === box.current)) {
      e.preventDefault();
      last.focus();
    } else if (!e.shiftKey && document.activeElement === last) {
      e.preventDefault();
      first.focus();
    }
  };

  return (
    <div
      className="fixed inset-0 z-50 flex justify-end bg-slate-950/50"
      onMouseDown={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <div
        ref={box}
        id={MENU_ID}
        role="dialog"
        aria-modal="true"
        aria-label="Menu"
        tabIndex={-1}
        onKeyDown={onKeyDown}
        className="flex h-full w-full max-w-xs flex-col gap-2 overflow-y-auto border-l border-slate-200 bg-white p-3 pb-[calc(0.75rem+env(safe-area-inset-bottom))] pt-[calc(0.75rem+env(safe-area-inset-top))] shadow-lg dark:border-slate-700 dark:bg-slate-900"
      >
        <div className="flex items-center justify-between gap-2">
          <h2 className="px-3 text-base font-semibold">Menu</h2>
          <button type="button" className={menuButton} onClick={onClose}>
            Close
          </button>
        </div>
        <nav aria-label="All pages">
          <ul className="flex flex-col gap-1">
            {DESTINATIONS.filter((d) => !("admin" in d) || isAdmin).map((d) => (
              <li key={d.to}>
                <Link
                  to={d.to}
                  activeOptions={"exact" in d ? { exact: true, includeSearch: false } : undefined}
                  className={itemClass}
                  activeProps={{ className: itemActive }}
                  onClick={onClose}
                >
                  {d.label}
                </Link>
              </li>
            ))}
          </ul>
        </nav>
        <div className="mt-auto flex flex-col gap-1 border-t border-slate-200 pt-2 dark:border-slate-800">
          <p className="px-3 py-1 text-xs text-slate-600 dark:text-slate-400">{who}</p>
          <InstallButton className={itemClass} onDone={onClose} />
          {onSignOut && (
            <button
              type="button"
              className={itemClass}
              onClick={() => {
                onClose();
                onSignOut();
              }}
            >
              Sign out <span className="sr-only">{signOutName}</span>
            </button>
          )}
        </div>
      </div>
    </div>
  );
}

const ICONS = {
  overview: "M4 13h6V4H4v9Zm0 7h6v-5H4v5Zm10 0h6v-9h-6v9Zm0-16v5h6V4h-6Z",
  findings: "M12 3 2.5 20h19L12 3Zm0 6v5m0 3v.5",
  series: "M3 17l5-6 4 3 5-8 4 5M3 21h18",
  runs: "M8 5v14l11-7L8 5Z",
  more: "M4 7h16M4 12h16M4 17h16",
} as const;

function Icon({ name }: { name: keyof typeof ICONS }) {
  return (
    <svg aria-hidden="true" viewBox="0 0 24 24" width="22" height="22" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round">
      <path d={ICONS[name]} />
    </svg>
  );
}

const barItem =
  "flex min-h-14 w-full flex-col items-center justify-center gap-0.5 px-1 text-xs font-medium text-slate-600 dark:text-slate-400";
const barActive = "text-teal-700 dark:text-teal-300";

/** The phone's bottom bar (spec 045): the four places an operator goes to, and the menu.
 * Fixed above the home indicator; the layout pads the page so that nothing ends behind it. */
export function BottomBar({ menuOpen, onMore }: { menuOpen: boolean; onMore: (from: HTMLElement) => void }) {
  return (
    <nav
      aria-label="Primary"
      className="fixed inset-x-0 bottom-0 z-40 border-t border-slate-200 bg-white pb-[env(safe-area-inset-bottom)] pl-[env(safe-area-inset-left)] pr-[env(safe-area-inset-right)] dark:border-slate-800 dark:bg-slate-900"
    >
      <ul className="mx-auto grid max-w-5xl grid-cols-5">
        <li>
          <Link to="/" activeOptions={{ exact: true, includeSearch: false }} className={barItem} activeProps={{ className: barActive }}>
            <Icon name="overview" />
            Overview
          </Link>
        </li>
        <li>
          <Link to="/findings" className={barItem} activeProps={{ className: barActive }}>
            <Icon name="findings" />
            Findings
          </Link>
        </li>
        <li>
          <Link to="/series" className={barItem} activeProps={{ className: barActive }}>
            <Icon name="series" />
            Series
          </Link>
        </li>
        <li>
          <Link to="/runs" className={barItem} activeProps={{ className: barActive }}>
            <Icon name="runs" />
            Runs
          </Link>
        </li>
        <li>
          <button type="button" className={barItem} aria-expanded={menuOpen} aria-controls={MENU_ID} onClick={(e) => onMore(e.currentTarget)}>
            <Icon name="more" />
            More
          </button>
        </li>
      </ul>
    </nav>
  );
}
