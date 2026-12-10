// Whether this tab may still use /admin/api. When the server answers 401 login_required (the
// login has ended) or 403 access_refused (this connection may never use Act-CI), the whole app
// stops: AppShell shows a full-page message instead of any page, then clears the query cache.
//
// Once blocked, every request fails straight away without reaching the server, so nothing polls
// a server that will only refuse. Only a full page load (after signing in) unblocks.

import { useSyncExternalStore } from "react";

export const LOGIN_REQUIRED = "login_required";
export const ACCESS_REFUSED = "access_refused";

export interface AppBlock {
  code: typeof LOGIN_REQUIRED | typeof ACCESS_REFUSED;
  /** The server's message (for access_refused, what to do about it). */
  message: string;
}

let block: AppBlock | null = null;
const listeners = new Set<() => void>();

export function appBlock(): AppBlock | null {
  return block;
}

/** Blocks the app. The first reason wins: a later one never replaces it. */
export function blockApp(next: AppBlock): void {
  if (block) return;
  block = next;
  for (const listener of [...listeners]) listener();
}

export function subscribeAppBlock(listener: () => void): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

export function useAppBlock(): AppBlock | null {
  return useSyncExternalStore(subscribeAppBlock, appBlock, appBlock);
}

/** For tests only. */
export function resetAppBlock(): void {
  block = null;
}
