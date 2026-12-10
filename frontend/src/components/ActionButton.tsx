// Buttons that keep the focus through their action (every page uses these, not `disabled`).

import { useLayoutEffect, type MouseEvent, type RefObject } from "react";
import { Button, cx, type ButtonProps } from "../omakase";

/**
 * A button that's off while its action (or another one it waits for) runs: it says so with
 * `aria-disabled` and ignores presses, including a form's Enter. It's never `disabled`, since a
 * browser moves the focus off a button the moment it's disabled, to the page itself.
 */
export function ActionButton({ off, plain, onClick, className, ...rest }: ButtonProps & { off: boolean; plain?: boolean }) {
  const props = {
    ...rest,
    className: cx(plain && "om-btn", "act-off", className),
    "aria-disabled": off || undefined,
    onClick: (event: MouseEvent<HTMLButtonElement>) => {
      if (off) event.preventDefault();
      else onClick?.(event);
    },
  };
  // `plain`: the bare om-btn look (no variant), as some server pages' buttons have.
  return plain ? <button type="button" {...props} /> : <Button {...props} />;
}

/** Focus `el` (a section heading) if the focus was lost: on the page itself, or on an element that's gone. */
export function focusIfLost(el: HTMLElement | null) {
  const active = document.activeElement;
  if (!active || active === document.body || !active.isConnected) el?.focus();
}

/**
 * When the element `ref` points to goes (its row removed by an action, or by a refresh) while it
 * holds the focus, hand the focus to the element with id `targetId` (a section heading with
 * tabIndex -1), so keyboard users aren't sent back to the top of the page.
 */
export function useFocusAfterRemoval(ref: RefObject<HTMLElement | null>, targetId: string) {
  // A layout effect's cleanup runs before React takes the element out of the page, while it
  // still knows whether it has the focus.
  useLayoutEffect(() => {
    const el = ref.current;
    return () => {
      if (el?.contains(document.activeElement)) requestAnimationFrame(() => focusIfLost(document.getElementById(targetId)));
    };
  }, [ref, targetId]);
}
