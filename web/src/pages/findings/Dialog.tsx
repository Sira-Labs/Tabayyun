import { useEffect, useId, useRef, type KeyboardEvent, type ReactNode } from "react";

const FOCUSABLE = "a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled])";

/** Where Tab stops inside `box`: not in a part that is hidden, not what was taken out of the
 * order, and of a radio group only the checked button. */
export function tabStops(box: HTMLElement | null): HTMLElement[] {
  const items = [...(box?.querySelectorAll<HTMLElement>(FOCUSABLE) ?? [])];
  const isRadio = (el: HTMLElement): el is HTMLInputElement => el instanceof HTMLInputElement && el.type === "radio";
  return items.filter((el) => {
    if (el.tabIndex < 0 || el.closest("[hidden]")) return false;
    if (!isRadio(el) || el.checked) return true;
    return !items.some((other) => isRadio(other) && other.checked && other.name === el.name && other.form === el.form);
  });
}

/** A modal dialog: labelled by its title, focus moves to its first field and returns to where
 * it was on close, Tab stays inside, and Escape or a click beside it closes it. `wide` is for
 * a dialog with more than a few fields (the share dialog, spec 041): a wider box that scrolls
 * inside the screen when it is taller. */
export function Dialog({ title, onClose, children, wide = false }: { title: string; onClose: () => void; children: ReactNode; wide?: boolean }) {
  const box = useRef<HTMLDivElement>(null);
  const titleId = useId();

  useEffect(() => {
    const before = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    const node = box.current;
    (tabStops(node)[0] ?? node)?.focus();
    return () => before?.focus();
  }, []);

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
    if (e.shiftKey && document.activeElement === first) {
      e.preventDefault();
      last.focus();
    } else if (!e.shiftKey && document.activeElement === last) {
      e.preventDefault();
      first.focus();
    }
  };

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/50 p-4"
      onMouseDown={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <div
        ref={box}
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        tabIndex={-1}
        onKeyDown={onKeyDown}
        className={`w-full space-y-4 rounded-lg border border-slate-200 bg-white p-4 shadow-lg dark:border-slate-700 dark:bg-slate-900 ${
          wide ? "max-h-full max-w-2xl overflow-y-auto" : "max-w-md"
        }`}
      >
        <h2 id={titleId} className="text-base font-semibold">
          {title}
        </h2>
        {children}
      </div>
    </div>
  );
}
