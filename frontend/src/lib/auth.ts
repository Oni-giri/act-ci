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
// a later /session worked, and an old /session can answer after a newer request got a 401. Each
// request takes a ticket when it's sent. A 401 (or refusal) signs the tab out only if no request
// sent after it has succeeded; a success signs it in (or sets the CSRF token) only if no request
// sent after it got a 401. Successes never cancel each other, nor do failures.
let issued = 0;
let lastOk = 0;
let lastOut = 0;

/** A ticket for a request about to be sent. */
export function requestTicket(): number {
  return ++issued;
}

/** True when a success to the request with this ticket may still sign the tab in. */
export function successIsCurrent(ticket: number | undefined): boolean {
  return ticket === undefined || ticket > lastOut;
}

/** True when a 401 or refusal to the request with this ticket may still sign the tab out. */
export function failureIsCurrent(ticket: number | undefined): boolean {
  return ticket === undefined || ticket > lastOk;
}

const listeners = new Set<() => void>();
let waiters: (() => void)[] = [];

// Signing out (signOut.ts): the form has gone to /logout and the page is about to be replaced.
// Nothing more is sent to /admin/api, and nothing changes on screen: no banner, no full-page
// message (a request racing the logout may answer 401), and queries wait instead of fetching.
// It only ends with the page (or a reload, if the browser brings the page back from its cache).
let signingOut = false;

/** The Sign out form was submitted: see above. */
export function beginSignOut(): void {
  signingOut = true;
}

export function isSigningOut(): boolean {
  return signingOut;
}

function set(next: AuthState): void {
  if (next.signedOut === state.signedOut && next.block === state.block) return;
  state = next;
  if (!next.signedOut && !next.block && !signingOut) {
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

/** True while signed out, blocked or signing out: queries must not send anything. */
export function isSignedOut(): boolean {
  return signingOut || state.signedOut || state.block !== null;
}

/** The server answered 401 login_required (to the request with this ticket). */
export function noteSignedOut(ticket?: number): void {
  if (signingOut || !failureIsCurrent(ticket)) return;
  if (ticket !== undefined) lastOut = Math.max(lastOut, ticket);
  if (!state.signedOut) set({ ...state, signedOut: true });
}

/**
 * Shows the full-page message. The first reason wins, except that "access refused" replaces
 * "sign in again": signing in can't help then, and the server's message says what will.
 */
export function blockApp(next: AppBlock, ticket?: number): void {
  const replaces = state.block?.code === LOGIN_REQUIRED && next.code === ACCESS_REFUSED;
  if (signingOut || (state.block && !replaces) || !failureIsCurrent(ticket)) return;
  if (ticket !== undefined) lastOut = Math.max(lastOut, ticket);
  set({ signedOut: state.signedOut || next.code === LOGIN_REQUIRED, block: next });
}

/** /session (or an action) worked: leave the signed-out or blocked state. */
export function noteSignedIn(ticket?: number): void {
  if (!successIsCurrent(ticket)) return;
  if (ticket !== undefined) lastOk = Math.max(lastOk, ticket);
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
  signingOut = false;
  waiters = [];
  issued = 0;
  lastOk = 0;
  lastOut = 0;
}

/** For tests only: how many queries are waiting to be signed in. */
export function signedInWaiterCount(): number {
  return waiters.length;
}
