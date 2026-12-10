// Shows lib/toasts.ts messages at the bottom of the screen (above the phone's bottom bar).
// Two live regions that are always there, so screen readers announce what's added: one polite
// (done, in progress) and one assertive (errors).
//
// Focus is never lost (rule 5): when the message that had focus goes (Dismiss, its action, or
// pushed out by newer ones), focus moves to the message now in its place, else to where it was
// before it came to the messages, else to the page (#main).

import { useLayoutEffect, useRef, type FocusEvent } from "react";
import { AppLink } from "../lib/links";
import { dismiss, holdToast, useToasts, type ToastItem } from "../lib/toasts";
import { StatusGlyph } from "../omakase";

const FOCUSABLE = "a[href], button:not([disabled])";

export function Toaster() {
  const items = useToasts();
  const box = useRef<HTMLDivElement>(null);
  // The element inside the messages that last had focus, its message's place among them, and
  // where focus was before it came in.
  const focused = useRef<{ el: HTMLElement; index: number } | null>(null);
  const returnTo = useRef<HTMLElement | null>(null);

  const onFocus = (event: FocusEvent<HTMLDivElement>) => {
    const target = event.target as HTMLElement;
    const toasts = [...box.current!.querySelectorAll(".act-toast")];
    const toastEl = target.closest(".act-toast");
    focused.current = { el: target, index: toastEl ? toasts.indexOf(toastEl) : 0 };
    const from = event.relatedTarget as HTMLElement | null;
    if (from && !box.current!.contains(from)) returnTo.current = from;
  };

  useLayoutEffect(() => {
    const last = focused.current;
    if (!last || last.el.isConnected) return;
    focused.current = null;
    const active = document.activeElement;
    if (active && active !== document.body && active.isConnected) return; // the user moved on
    const toasts = [...box.current!.querySelectorAll(".act-toast")];
    const next = toasts[Math.min(last.index, toasts.length - 1)]?.querySelector<HTMLElement>(FOCUSABLE);
    const back = returnTo.current?.isConnected ? returnTo.current : null;
    (next ?? back ?? document.getElementById("main"))?.focus({ preventScroll: true });
  }, [items]);

  return (
    // Usable while a dialog is open (Omakase's dialogs make everything else inert).
    <div className="act-toasts" data-om-keep-active="" ref={box} onFocus={onFocus}>
      <div aria-live="polite" className="act-toast-region">
        {items.filter((it) => it.kind !== "error").map((it) => (
          <Toast key={it.id} item={it} />
        ))}
      </div>
      <div aria-live="assertive" className="act-toast-region">
        {items.filter((it) => it.kind === "error").map((it) => (
          <Toast key={it.id} item={it} />
        ))}
      </div>
    </div>
  );
}

function Toast({ item }: { item: ToastItem }) {
  const hold = (on: boolean) => () => holdToast(item.id, on);
  return (
    <div
      className="om-toast act-toast"
      onMouseEnter={hold(true)}
      onMouseLeave={hold(false)}
      onFocus={hold(true)}
      onBlur={hold(false)}
    >
      {item.kind === "pending" ? (
        <span className="om-spin" aria-hidden="true" />
      ) : (
        <StatusGlyph status={item.kind === "success" ? "done" : "returned"} />
      )}
      <span className="act-toast-text">{item.message}</span>
      {item.action?.href !== undefined ? (
        <AppLink className="om-toast-act" href={item.action.href} onClick={() => dismiss(item.id)}>
          {item.action.label}
        </AppLink>
      ) : item.action?.onClick ? (
        <button
          type="button"
          className="om-toast-act"
          onClick={() => {
            item.action!.onClick!();
            dismiss(item.id);
          }}
        >
          {item.action.label}
        </button>
      ) : null}
      {item.kind !== "pending" ? (
        <button type="button" className="om-toast-act" onClick={() => dismiss(item.id)} aria-label={`Dismiss: ${item.message}`}>
          Dismiss
        </button>
      ) : null}
    </div>
  );
}
