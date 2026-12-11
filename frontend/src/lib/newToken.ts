// New API tokens whose answer came after the user started leaving the API tokens page (ACT-51).
// The server made them, and a value can never be shown again, so none is dropped: a dialog at the
// app's root shows each, once, oldest first (components/NewToken.tsx). Memory only, like the
// page's own copy: gone on Done or when the page is left (never in a cache or browser storage).
//
// While a token is being made, leaving the whole page (a reload, closing the tab) asks first: the
// answer would be lost with the page.

import { useSyncExternalStore } from "react";
import type { CreatedToken } from "./admin";

// Oldest first: each shows until Done, so none replaces another.
let queue: readonly CreatedToken[] = [];
const listeners = new Set<() => void>();

function changed(): void {
  for (const listener of [...listeners]) listener();
}

/** Shows the token in the dialog, after any already waiting there. */
export function showNewTokenElsewhere(created: CreatedToken): void {
  queue = [...queue, created];
  changed();
}

/** Done with the token on screen: forget its value, and show the next. */
export function doneWithNewToken(): void {
  if (!queue.length) return;
  queue = queue.slice(1);
  changed();
}

/** The page is being left: forget every value. */
export function forgetNewTokens(): void {
  if (!queue.length) return;
  queue = [];
  changed();
}

/** The token the dialog shows now, or null. */
export function useNewTokenElsewhere(): CreatedToken | null {
  return useSyncExternalStore(
    (listener) => {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
    () => queue[0] ?? null,
    () => null,
  );
}

let creating = 0;

function askBeforeLeaving(event: BeforeUnloadEvent): void {
  event.preventDefault();
  // Older browsers need a value; none shows it.
  event.returnValue = "";
}

/** A token is being made: until `done` is called, leaving the page asks first. */
export function creatingToken(): () => void {
  if (creating++ === 0) window.addEventListener("beforeunload", askBeforeLeaving);
  let ended = false;
  return () => {
    if (ended) return;
    ended = true;
    if (--creating === 0) window.removeEventListener("beforeunload", askBeforeLeaving);
  };
}
