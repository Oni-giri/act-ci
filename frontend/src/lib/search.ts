// Whether the search popup is open: the "/" and Cmd/Ctrl+K shortcuts, the phone's Search button
// and the popup itself share it.

import { useSyncExternalStore, type ReactNode } from "react";
import type { PaletteItem } from "../omakase";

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

/** What the popup lists: Omakase's PaletteItem, plus other words it can be found by. */
export interface SearchItem {
  id: string;
  label: string;
  hint?: string;
  /** Matched too, besides the label and the hint (a page's path, say). */
  also?: readonly string[];
  glyph?: ReactNode;
  run: () => void;
}

/**
 * The popup's lists for what's typed. Omakase's palette matches the label only, so an item found
 * by its hint or its other words gets that text added to its label, which also shows why it's
 * listed ("Repositories: manage repositories · /repos"). Its own filter then keeps it.
 */
export function searchGroups(
  groups: ReadonlyArray<{ label: string; items: readonly SearchItem[] }>,
  query: string,
): Array<{ label: string; items: PaletteItem[] }> {
  const q = query.toLowerCase(); // as Omakase compares
  return groups.map((group) => ({
    label: group.label,
    items: group.items.map(({ also, ...item }) => {
      if (!q || item.label.toLowerCase().includes(q)) return item;
      const found = [item.hint, ...(also ?? [])].find((text) => text?.toLowerCase().includes(q));
      return found === undefined ? item : { ...item, label: `${item.label} · ${found}`, hint: undefined };
    }),
  }));
}
