import { useEffect, useId, useRef, useState, type ReactNode } from "react";
import { createPortal } from "react-dom";
import { Button, Modal } from "../omakase";

/** A click this soon after a finished hold is let go is the release's own click. */
const RELEASE_CLICK_MS = 500;

/** What a plain click asks before the action runs. */
export interface HoldConfirm {
  /** The question ("Revoke token ci-bot?"). */
  title: string;
  /** What happens ("It stops working at once."). */
  body: ReactNode;
  /** The confirming button's label ("Revoke"). */
  action: string;
}

/**
 * Press and hold to confirm (mouse, touch, Space or Enter). While the action runs, the button
 * says so and ignores presses: nothing shows as done before the server confirms.
 *
 * Its description tells keyboard users how ("Press and hold Space or Enter"). A plain click
 * (a short press, or a screen reader's "activate", which is a click and can't be held) asks
 * instead, in a small dialog whose focus starts on Cancel; so does a key let go too soon. The
 * click that ends a finished hold asks nothing. The dialog is drawn at the end of the page's
 * body, not where the button is: inside a table's sticky actions cell, the next rows' cells
 * would paint above it, and it would take the cell's nowrap and alignment.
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
  confirm: question,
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
  /** What a plain click asks. */
  confirm: HoldConfirm;
  /** How long to hold, in ms. */
  duration?: number;
}) {
  const hintId = useId();
  const [progress, setProgress] = useState(0);
  const [asking, setAsking] = useState(false);
  const timer = useRef<number | null>(null);
  // A hold just finished: the click that comes as it's let go (pointer up, or Space) asks nothing.
  // Enter's hold has no such click, so only a click soon after the release counts as that one.
  const held = useRef(false);
  const releasedAt = useRef(0);
  const cancel = useRef<HTMLButtonElement>(null);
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
    held.current = false;
    const t0 = Date.now();
    timer.current = window.setInterval(() => {
      const next = Math.min(100, ((Date.now() - t0) / duration) * 100);
      setProgress(next);
      if (next >= 100) {
        stop();
        held.current = true;
        confirm.current();
      }
    }, 30);
  };
  useEffect(() => stop, []);
  // A hold in progress when another action starts doesn't complete.
  useEffect(() => {
    if (off) {
      stop();
      setAsking(false);
    }
  }, [off]);
  const release = () => {
    if (held.current) releasedAt.current = Date.now();
    stop();
  };
  const onClick = () => {
    const endsHold = held.current && Date.now() - releasedAt.current < RELEASE_CLICK_MS;
    held.current = false;
    if (!endsHold && !off) setAsking(true);
  };
  const answer = (yes: boolean) => {
    setAsking(false);
    if (yes && !off) confirm.current();
  };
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
        onPointerUp={release}
        onPointerLeave={stop}
        onPointerCancel={stop}
        onBlur={stop}
        onClick={onClick}
        onKeyDown={(e) => {
          if (!isHoldKey(e.key)) return;
          e.preventDefault();
          // A key held past the end of a hold repeats: that doesn't start another.
          if (!e.repeat) start();
        }}
        onKeyUp={(e) => {
          if (!isHoldKey(e.key)) return;
          // Let go too soon: ask, as a click does (whether the key also clicks depends on the browser).
          const tooSoon = timer.current != null;
          release();
          if (tooSoon) setAsking(true);
        }}
      >
        <span className="om-hold-fill" style={{ width: `${progress}%` }} />
        <span>{busy ? busyLabel : label}</span>
      </button>
      <span id={hintId} hidden>
        Press and hold Space or Enter
      </span>
      {createPortal(
        <Modal
          open={asking}
          title={question.title}
          onClose={() => answer(false)}
          initialFocus={cancel}
          width={440}
          footer={
            <>
              <Button ref={cancel} onClick={() => answer(false)}>
                Cancel
              </Button>
              <Button variant="danger" onClick={() => answer(true)}>
                {question.action}
              </Button>
            </>
          }
        >
          <p className="act-hold-q">{question.body}</p>
        </Modal>,
        document.body,
      )}
    </>
  );
}
