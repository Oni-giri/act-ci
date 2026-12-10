// Short messages after an action ("Run queued", "Couldn't save"), shown by <Toaster> in the app
// shell. Pages and hooks call `toast` (or useToast); nothing else shows messages this way.
//
//   toast.success("Run queued", { action: { label: "Open", href: "/runs/run_1" } });
//   const t = toast.pending("Clearing old logs…");  t.success("Cleared 12 MB");  // or t.error(...)
//
// Success and pending messages are announced politely; errors are announced at once and stay
// until dismissed. A success message goes after 5 s, but not while the pointer or focus is on it;
// one with an action stays until dismissed, so a keyboard user has time to reach it (WCAG 2.2.1).
// Text only: messages render as text, never as HTML.

import { useSyncExternalStore } from "react";

export type ToastKind = "pending" | "success" | "error";

export interface ToastAction {
  label: string;
  /** A link (a real <a href>), or… */
  href?: string;
  /** …a button. */
  onClick?: () => void;
}

export interface ToastItem {
  id: number;
  kind: ToastKind;
  message: string;
  action?: ToastAction;
}

export interface ToastOptions {
  action?: ToastAction;
}

/** How long a success message without an action stays, unless the pointer or focus is on it. */
export const TOAST_MS = 5_000;
/** At most this many at once: the oldest goes first. */
export const MAX_TOASTS = 3;

let items: readonly ToastItem[] = [];
let nextId = 1;
const listeners = new Set<() => void>();
const timers = new Map<number, ReturnType<typeof setTimeout>>();
const held = new Set<number>();

function emit(next: readonly ToastItem[]): void {
  items = next;
  for (const listener of [...listeners]) listener();
}

function clearTimer(id: number): void {
  const timer = timers.get(id);
  if (timer !== undefined) clearTimeout(timer);
  timers.delete(id);
}

function schedule(item: ToastItem): void {
  clearTimer(item.id);
  if (item.kind !== "success" || item.action || held.has(item.id)) return;
  timers.set(
    item.id,
    setTimeout(() => dismiss(item.id), TOAST_MS),
  );
}

function put(item: ToastItem): void {
  const others = items.filter((it) => it.id !== item.id);
  const existing = items.findIndex((it) => it.id === item.id);
  let next = existing >= 0 ? items.map((it) => (it.id === item.id ? item : it)) : [...others, item];
  while (next.length > MAX_TOASTS) {
    const [oldest, ...rest] = next;
    clearTimer(oldest!.id);
    held.delete(oldest!.id);
    next = rest;
  }
  emit(next);
  schedule(item);
}

export interface ToastHandle {
  id: number;
  success(message: string, options?: ToastOptions): void;
  error(message: string, options?: ToastOptions): void;
  dismiss(): void;
}

function show(kind: ToastKind, message: string, options: ToastOptions = {}): ToastHandle {
  const id = nextId++;
  put({ id, kind, message, ...(options.action ? { action: options.action } : {}) });
  const update = (next: ToastKind) => (text: string, more: ToastOptions = {}) => {
    // Already dismissed (or pushed out): show the outcome anyway, it matters.
    put({ id, kind: next, message: text, ...(more.action ? { action: more.action } : {}) });
  };
  return { id, success: update("success"), error: update("error"), dismiss: () => dismiss(id) };
}

export function dismiss(id: number): void {
  clearTimer(id);
  held.delete(id);
  if (items.some((it) => it.id === id)) emit(items.filter((it) => it.id !== id));
}

/** The pointer or focus is on a message: keep it until released. */
export function holdToast(id: number, hold: boolean): void {
  if (hold) {
    held.add(id);
    clearTimer(id);
  } else {
    held.delete(id);
    const item = items.find((it) => it.id === id);
    if (item) schedule(item);
  }
}

export const toast = {
  success: (message: string, options?: ToastOptions) => show("success", message, options),
  error: (message: string, options?: ToastOptions) => show("error", message, options),
  pending: (message: string, options?: ToastOptions) => show("pending", message, options),
  dismiss,
};

export function toastItems(): readonly ToastItem[] {
  return items;
}

function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

/** The messages on screen (for <Toaster>). */
export function useToasts(): readonly ToastItem[] {
  return useSyncExternalStore(subscribe, toastItems, toastItems);
}

/** For pages and hooks: the same as importing `toast`. */
export function useToast(): typeof toast {
  return toast;
}

/** For tests only. */
export function resetToasts(): void {
  for (const id of timers.keys()) clearTimer(id);
  held.clear();
  items = [];
  nextId = 1;
}
