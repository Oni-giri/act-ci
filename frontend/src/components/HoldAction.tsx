import { useEffect, useId, useRef, useState } from "react";

/**
 * Press and hold to confirm (mouse, touch, Space or Enter). While the action runs, the button
 * says so and ignores presses: nothing shows as done before the server confirms.
 *
 * Its description tells keyboard users how ("Press and hold Space or Enter").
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
  busyAriaLabel,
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
  /** The same while busy ("Revoking ci-bot…"), so the name keeps its context. */
  busyAriaLabel?: string;
  onConfirm: () => void;
  /** How long to hold, in ms. */
  duration?: number;
}) {
  const hintId = useId();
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
    <>
      <button
        type="button"
        className="om-btn om-btn-d om-btn-sm om-hold act-off"
        aria-disabled={off || undefined}
        aria-label={busy ? busyAriaLabel : ariaLabel}
        aria-describedby={hintId}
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
      <span id={hintId} hidden>
        Press and hold Space or Enter
      </span>
    </>
  );
}
