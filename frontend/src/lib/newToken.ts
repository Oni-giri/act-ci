// A new API token whose answer came after the user left the API tokens page (ACT-51). The server
// made it, and its value can never be shown again, so it isn't dropped: a dialog shows it over
// whatever page they're on (AppShell), once. Memory only, like the page's own copy: gone when the
// dialog is closed or the page is left (never in a cache or browser storage).
//
// While a token is being made, leaving the whole page (a reload, closing the tab) asks first: the
// answer would be lost with the page.

import { useSyncExternalStore } from "react";
import type { CreatedToken } from "./admin";

let shown: CreatedToken | null = null;
const listeners = new Set<() => void>();

function changed(): void {
  for (const listener of [...listeners]) listener();
}

/** Shows the token in the dialog (the API tokens page has gone). */
export function showNewTokenElsewhere(created: CreatedToken): void {
  shown = created;
  changed();
}

/** The dialog was closed, or the page left: forget the value. */
export function forgetNewTokenElsewhere(): void {
  if (shown === null) return;
  shown = null;
  changed();
}

export function useNewTokenElsewhere(): CreatedToken | null {
  return useSyncExternalStore(
    (listener) => {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
    () => shown,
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
