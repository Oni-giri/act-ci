// One clock for everything that counts up while it's shown (a running run's time): one timer
// for the whole page, running only while something is subscribed.

import { useSyncExternalStore } from "react";

const TICK_MS = 1_000;
const listeners = new Set<() => void>();
let timer: ReturnType<typeof setInterval> | null = null;
let now = Date.now();

function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  if (timer === null) {
    now = Date.now();
    timer = setInterval(() => {
      now = Date.now();
      for (const l of listeners) l();
    }, TICK_MS);
  }
  return () => {
    listeners.delete(listener);
    if (listeners.size === 0 && timer !== null) {
      clearInterval(timer);
      timer = null;
    }
  };
}

const read = () => now;
const never = () => () => {};

/** The time (ms), once a second while `on`; when off, no timer and the time of the last tick. */
export function useNow(on: boolean): number {
  return useSyncExternalStore(on ? subscribe : never, read, read);
}
