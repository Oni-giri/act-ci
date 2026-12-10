// Parts shared by the Repositories, Limits and Schedules pages (ACT-48).

import { useEffect, useRef, useState, type ReactNode } from "react";
import { AppLink } from "../../lib/links";
import { Button, cx, type ButtonProps } from "../../omakase";

/** The page's heading row: title and one line under it, and whatever goes on the right. */
export function PageHead({ title, sub, children }: { title: ReactNode; sub: ReactNode; children?: ReactNode }) {
  return (
    <header className="act-rp-head">
      <div>
        <h1 className="om-page-t">{title}</h1>
        <p className="om-hint act-rp-sub">{sub}</p>
      </div>
      {children}
    </header>
  );
}

export function BackToRepos() {
  return (
    <AppLink href="/repos" className="om-btn om-btn-g">
      Back to repositories
    </AppLink>
  );
}

/**
 * A button that's off while its action (or another one it waits for) runs: it says so with
 * `aria-disabled` and ignores presses, including a form's Enter. It's never `disabled`, since a
 * browser moves the focus off a button the moment it's disabled, to the page itself.
 */
export function ActionButton({ off, onClick, className, ...rest }: ButtonProps & { off: boolean }) {
  return (
    <Button
      {...rest}
      className={cx("act-rp-off", className)}
      aria-disabled={off || undefined}
      onClick={(event) => {
        if (off) event.preventDefault();
        else onClick?.(event);
      }}
    />
  );
}

/** Focus `el` (a section heading) if the focus was lost: on the page itself, or on an element that's gone. */
export function focusIfLost(el: HTMLElement | null) {
  const active = document.activeElement;
  if (!active || active === document.body || !active.isConnected) el?.focus();
}

/**
 * Press and hold to confirm (mouse, touch, Space or Enter). While the action runs, the button
 * says so and ignores presses: nothing shows as done before the server confirms.
 *
 * It stays one and the same element through every state, and is never `disabled` (only
 * `aria-disabled`), so the focus stays on it while and after the action runs. Omakase's
 * HoldButton has neither a disabled state nor a name of its own, hence this copy of it.
 */
export function HoldAction({
  label,
  busyLabel,
  busy,
  disabled = false,
  ariaLabel,
  onConfirm,
  duration = 1200,
}: {
  label: string;
  busyLabel: string;
  /** This action is running. */
  busy: boolean;
  /** Another action of the same kind is running. */
  disabled?: boolean;
  /** The name with its context ("Hold to remove api"), when the label alone isn't enough. */
  ariaLabel?: string;
  onConfirm: () => void;
  /** How long to hold, in ms. */
  duration?: number;
}) {
  const [progress, setProgress] = useState(0);
  const timer = useRef<number | null>(null);
  const confirm = useRef(onConfirm);
  confirm.current = onConfirm;
  const off = busy || disabled;
  const stop = () => {
    if (timer.current != null) window.clearInterval(timer.current);
    timer.current = null;
    setProgress(0);
  };
  const start = () => {
    if (off || timer.current != null) return;
    const t0 = Date.now();
    timer.current = window.setInterval(() => {
      const next = Math.min(100, ((Date.now() - t0) / duration) * 100);
      setProgress(next);
      if (next >= 100) {
        stop();
        confirm.current();
      }
    }, 30);
  };
  useEffect(() => stop, []);
  // A hold in progress when another action starts doesn't complete.
  useEffect(() => {
    if (off) stop();
  }, [off]);
  const isHoldKey = (key: string) => key === " " || key === "Enter";
  return (
    <button
      type="button"
      className="om-btn om-btn-d om-btn-sm om-hold act-rp-off"
      aria-disabled={off || undefined}
      aria-label={busy ? undefined : ariaLabel}
      onPointerDown={start}
      onPointerUp={stop}
      onPointerLeave={stop}
      onPointerCancel={stop}
      onBlur={stop}
      onKeyDown={(e) => {
        if (!isHoldKey(e.key)) return;
        e.preventDefault();
        start();
      }}
      onKeyUp={(e) => {
        if (isHoldKey(e.key)) stop();
      }}
    >
      <span className="om-hold-fill" style={{ width: `${progress}%` }} />
      <span>{busy ? busyLabel : label}</span>
    </button>
  );
}

/**
 * A table that scrolls sideways inside its own box (never the page, at 390 px). It can take
 * focus, so keyboard users can scroll it too.
 */
export function ScrollTable({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="act-rp-scroll" role="region" aria-label={label} tabIndex={0}>
      <table className="om-table act-rp-table">{children}</table>
    </div>
  );
}

/** The repository id in the address can't be one, or the server doesn't know it. */
export function RepoNotFound() {
  return (
    <div className="om-empty">
      This repository doesn't exist, or was removed.{" "}
      <AppLink href="/repos" className="om-link act-link-inline">
        Open the repositories
      </AppLink>
    </div>
  );
}
