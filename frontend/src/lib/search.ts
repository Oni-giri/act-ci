// Whether the search popup is open: the "/" and Cmd/Ctrl+K shortcuts, the phone's Search button
// and the popup itself share it.

import { useSyncExternalStore } from "react";

let open = false;
const listeners = new Set<() => void>();

function set(next: boolean): void {
  if (next === open) return;
  open = next;
  for (const listener of [...listeners]) listener();
}

export const openSearch = () => set(true);
export const closeSearch = () => set(false);
export const toggleSearch = () => set(!open);
export const searchOpen = () => open;

export function useSearchOpen(): boolean {
  return useSyncExternalStore(
    (listener) => {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
    searchOpen,
    () => false,
  );
}
