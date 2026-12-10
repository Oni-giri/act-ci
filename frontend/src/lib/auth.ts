// Whether this tab may still use /admin/api.
//
// - Signed out (401 login_required) is soft: the login ended, but nothing on screen is thrown
//   away. Queries pause (they wait without sending anything, see data.ts) and keep their data,
//   AppShell shows a banner with a "Sign in again" link (new tab), and a form keeps what was
//   typed: its action fails with an inline error instead. The tab checks /session again when it's
//   shown or focused (session.ts); once signed in, everything refreshes.
// - Blocked is the full-page message (BlockedPage): 403 access_refused (this connection may never
//   use Act-CI), or a 401 when a page had nothing to show yet. It also recovers by itself once
//   /session works again.
//
// The query cache is kept while signed out: it only holds what this tab already showed. It's
// cleared on Sign out (signOut.ts) and when access is refused. Act-CI has one admin (one
// password, or a login proxy in front of one user), so whoever signs in again may see the same
// data, and there's no other user to clear it for.

import { useSyncExternalStore } from "react";

export const LOGIN_REQUIRED = "login_required";
export const ACCESS_REFUSED = "access_refused";

export interface AppBlock {
  code: typeof LOGIN_REQUIRED | typeof ACCESS_REFUSED;
  /** The server's message (for access_refused, what to do about it). */
  message: string;
}

export interface AuthState {
  /** The login ended: queries pause, cached data stays, and a banner says so. */
  signedOut: boolean;
  /** The full-page message instead of any page, or null. */
  block: AppBlock | null;
}

const OK: AuthState = { signedOut: false, block: null };
let state: AuthState = OK;

// Answers can arrive out of order: a request sent before the login came back can answer 401 after
// a later /session worked, and an old /session can answer after a newer one failed. Each request
// takes a ticket when it's sent; an answer changes the state only if no later-sent request's
// answer already did (a later request wins).
let issued = 0;
let applied = 0;

/** A ticket for a request about to be sent (see noteSignedIn and noteSignedOut). */
export function requestTicket(): number {
  return ++issued;
}

/** True when an answer to the request with this ticket may still change the state. */
export function isCurrentTicket(ticket: number | undefined): boolean {
  return ticket === undefined || ticket >= applied;
}

function take(ticket: number | undefined): boolean {
  if (!isCurrentTicket(ticket)) return false;
  if (ticket !== undefined) applied = ticket;
  return true;
}
const listeners = new Set<() => void>();
let waiters: (() => void)[] = [];

function set(next: AuthState): void {
  if (next.signedOut === state.signedOut && next.block === state.block) return;
  state = next;
  if (!next.signedOut && !next.block) {
    const ready = waiters;
    waiters = [];
    for (const resume of ready) resume();
  }
  for (const listener of [...listeners]) listener();
}

export function authState(): AuthState {
  return state;
}

export function appBlock(): AppBlock | null {
  return state.block;
}

/** True while signed out or blocked: queries must not send anything. */
export function isSignedOut(): boolean {
  return state.signedOut || state.block !== null;
}

/** The server answered 401 login_required (to the request with this ticket). */
export function noteSignedOut(ticket?: number): void {
  if (!take(ticket)) return;
  if (!state.signedOut) set({ ...state, signedOut: true });
}

/** Shows the full-page message. The first reason wins: a later one never replaces it. */
export function blockApp(next: AppBlock, ticket?: number): void {
  if (state.block || !take(ticket)) return;
  set({ signedOut: state.signedOut || next.code === LOGIN_REQUIRED, block: next });
}

/** /session (or an action) worked: leave the signed-out or blocked state. */
export function noteSignedIn(ticket?: number): void {
  if (!take(ticket)) return;
  set(OK);
}

/** Resolves once signed in again; rejects if `signal` aborts first. */
export function whenSignedIn(signal?: AbortSignal): Promise<void> {
  if (!isSignedOut()) return Promise.resolve();
  return new Promise((resolve, reject) => {
    const resume = () => {
      signal?.removeEventListener("abort", abort);
      resolve();
    };
    const abort = () => {
      waiters = waiters.filter((w) => w !== resume);
      reject(signal!.reason ?? new DOMException("Aborted", "AbortError"));
    };
    if (signal?.aborted) return abort();
    signal?.addEventListener("abort", abort, { once: true });
    waiters.push(resume);
  });
}

export function subscribeAuth(listener: () => void): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

export function useAuthState(): AuthState {
  return useSyncExternalStore(subscribeAuth, authState, authState);
}

export function useAppBlock(): AppBlock | null {
  return useAuthState().block;
}

/** For tests only. */
export function resetAppBlock(): void {
  state = OK;
  waiters = [];
  issued = 0;
  applied = 0;
}

/** For tests only: how many queries are waiting to be signed in. */
export function signedInWaiterCount(): number {
  return waiters.length;
}
