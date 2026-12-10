// Shows lib/toasts.ts messages at the bottom of the screen (above the phone's bottom bar).
// Two live regions that are always there, so screen readers announce what's added: one polite
// (done, in progress) and one assertive (errors).

import { AppLink } from "../lib/links";
import { dismiss, holdToast, useToasts, type ToastItem } from "../lib/toasts";
import { StatusGlyph } from "../omakase";

export function Toaster() {
  const items = useToasts();
  return (
    // Usable while a dialog is open (Omakase's dialogs make everything else inert).
    <div className="act-toasts" data-om-keep-active="">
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
