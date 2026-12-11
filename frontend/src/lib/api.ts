// The only code that talks to /admin/api. Pages never call it directly; they use the data hooks
// in data.ts (rule 6 of the frontend plan).
//
// - Every response's X-Act-CI-Build is noted (build.ts), errors included, so an old tab loads the
//   new app at its next navigation (buildWatch.ts).
// - Actions (POST, PUT, DELETE) send X-CSRF-Token. The token comes from GET /session and is kept
//   in memory only (never in the query cache). When the server answers 403 csrf_invalid (the token
//   or its cookie expired), the action gets a new token and is sent once more: the server refused
//   it before doing anything. No other error is ever retried.
// - 401 login_required signs the tab out softly (auth.ts): queries stop sending anything and keep
//   their data, and an action fails with that error, so its form keeps what was typed. Only
//   probeSession (and an action the user sends) reaches the server until /session works again.
// - 403 access_refused stops the whole app (auth.ts).

import { useSyncExternalStore } from "react";
import type { components, paths } from "../api/types";
import {
  ACCESS_REFUSED,
  appBlock,
  blockApp,
  failureIsCurrent,
  isSignedOut,
  isSigningOut,
  LOGIN_REQUIRED,
  noteSignedIn,
  noteSignedOut,
  requestTicket,
  successIsCurrent,
} from "./auth";
import { browser } from "./browser";
import { BUILD_HEADER, noteServerBuild } from "./build";
import { dropEarlyReads, notePreloadUsed, takeEarlyRead, unusedPreloads, untilAborted } from "./earlyReads";

export const API_BASE = "/admin/api";
export const CSRF_HEADER = "X-CSRF-Token";
export const CSRF_INVALID = "csrf_invalid";
export const ORIGIN_REJECTED = "origin_rejected";
export const SIGNING_OUT = "signing_out";
/** A successful answer that isn't the JSON Act-CI sends: a proxy's web page, or a cut-off body. */
export const NOT_JSON = "not_json";

// ---- Types generated from the server's schema (src/api/types.ts) ----

/** A response or request model of the admin API, by name: ApiSchema<"AdminShell">. */
export type ApiSchema<N extends keyof components["schemas"]> = components["schemas"][N];
type Method = "get" | "post" | "put" | "delete" | "patch";
/** Every admin API URL template, such as "/admin/api/runs/{run_id}". */
export type ApiPath = keyof paths;
/** The JSON a route answers with on success. */
export type ApiOk<P extends ApiPath, M extends Method = "get"> = paths[P][M] extends {
  responses: { 200: { content: { "application/json": infer T } } };
}
  ? T
  : never;
/** The JSON body a route takes, or undefined. */
export type ApiBody<P extends ApiPath, M extends Method> = paths[P][M] extends {
  requestBody?: { content: { "application/json": infer B } };
}
  ? B
  : undefined;
type ParamNames<S extends string> = S extends `${string}{${infer N}}${infer Rest}` ? N | ParamNames<Rest> : never;
/** The values for a template's {placeholders}, or undefined when it has none. */
export type ApiParams<P extends string> = [ParamNames<P>] extends [never] ? undefined : Record<ParamNames<P>, string>;

/** The path to pass to apiRequest for a template: "/admin/api/runs/{run_id}" -> "/runs/run_1". */
export function apiPath<P extends ApiPath>(template: P, ...[params]: ApiParams<P> extends undefined ? [] : [ApiParams<P>]): string {
  if (!template.startsWith(API_BASE + "/")) throw new Error(`Not an admin API URL: ${template}`);
  const values = (params ?? {}) as Record<string, string>;
  return template.slice(API_BASE.length).replace(/\{([^}]+)\}/g, (_, name: string) => {
    const value = values[name];
    if (value === undefined || value === "") throw new Error(`No value for {${name}} in ${template}`);
    return encodeURIComponent(value);
  });
}

export class ApiError extends Error {
  readonly status: number;
  readonly code: string | null;
  readonly fields: unknown;

  constructor(status: number, message: string, code: string | null = null, fields: unknown = undefined) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
    this.fields = fields;
  }
}

export interface ApiRequestInit {
  method?: "GET" | "POST" | "PUT" | "DELETE";
  body?: unknown;
  signal?: AbortSignal;
  /**
   * For GET requests made for an action (the CSRF token): a login proxy's redirect is reported
   * like an action's, without reloading the page.
   */
  forAction?: boolean;
  /** probeSession's /session request, the one GET sent while signed out or blocked. */
  probe?: boolean;
  /** Called with the ticket (auth.ts) of the request whose answer is returned. */
  onTicket?: (ticket: number) => void;
}

export interface ApiDeps {
  fetch: typeof fetch;
  /**
   * Called when a login proxy (such as Umbrel's) redirects: a full load shows its login page.
   * Returns true when it started a reload.
   */
  onLoginRedirect: () => boolean;
}

export const LOGIN_REDIRECT = "login_redirect";
export const LOGIN_REQUIRED_MESSAGE = "Admin login required";
export const LOGIN_RELOAD_KEY = "act-ci:login-redirect-reload";
export const LOGIN_RELOAD_INTERVAL_MS = 30_000;

/**
 * Reload the page for a login redirect at most once every 30 seconds per tab, so a redirect that
 * a reload doesn't fix (a proxy that redirects every fetch, a slash redirect) never loops.
 * Without sessionStorage there's no way to tell, so it never reloads. Returns true when it did.
 */
export function reloadForLoginRedirect(
  storage: Pick<Storage, "getItem" | "setItem"> | null,
  reload: () => void,
  now: number = Date.now(),
): boolean {
  try {
    if (!storage) return false;
    const last = Number(storage.getItem(LOGIN_RELOAD_KEY));
    // abs(): a clock set back doesn't block reloads for long, nor allow a loop.
    if (Number.isFinite(last) && last > 0 && Math.abs(now - last) < LOGIN_RELOAD_INTERVAL_MS) return false;
    storage.setItem(LOGIN_RELOAD_KEY, String(now));
  } catch {
    return false;
  }
  reload();
  return true;
}

const browserDeps = (): ApiDeps => ({
  fetch: (...args) => globalThis.fetch(...args),
  onLoginRedirect: () => reloadForLoginRedirect(browser.sessionStorage(), () => browser.reload()),
});

export async function apiRequest<T>(
  path: string,
  init: ApiRequestInit = {},
  deps: ApiDeps = browserDeps(),
): Promise<T> {
  if (!path.startsWith("/") || path.startsWith("//")) {
    throw new Error(`API paths start with one "/": ${path}`);
  }
  const method = init.method ?? "GET";
  // Signing out (auth.ts): nothing at all, not even the probe or an action.
  if (isSigningOut()) throw new ApiError(0, "Signing out.", SIGNING_OUT);
  // Nothing more to send once access was refused, and no reads once the login has ended
  // (auth.ts): only the probe and what the user asks for (an action) go out.
  if (!init.probe) {
    const blocked = appBlock();
    if (blocked?.code === ACCESS_REFUSED) throw new ApiError(403, blocked.message, blocked.code);
    if (method === "GET" && !init.forAction && isSignedOut()) {
      throw new ApiError(401, blocked?.message ?? LOGIN_REQUIRED_MESSAGE, LOGIN_REQUIRED);
    }
  }
  if (method === "GET") return readResponse<T>(await send(path, method, init, deps, null), method, init, deps);
  let token = await csrfToken(deps, init.signal);
  let sent = await send(path, method, init, deps, token);
  if (sent.response.status === 403 && sent.response.type !== "opaqueredirect") {
    const error = await toApiError(sent.response);
    if (error.code !== CSRF_INVALID) throw handleError(error, sent.ticket);
    // Refused before doing anything, so sending it once more is safe. Never twice.
    token = await freshCsrfToken(deps, token);
    sent = await send(path, method, init, deps, token);
  }
  return readResponse<T>(sent, method, init, deps);
}

interface Sent {
  response: Response;
  /** Taken as the request was sent (auth.ts): a later request's answer wins. */
  ticket: number;
}

async function send(
  path: string,
  method: string,
  init: ApiRequestInit,
  deps: ApiDeps,
  token: string | null,
): Promise<Sent> {
  const headers: Record<string, string> = { Accept: "application/json" };
  let body: string | undefined;
  if (init.body !== undefined) {
    headers["Content-Type"] = "application/json";
    body = JSON.stringify(init.body);
  }
  if (token !== null) headers[CSRF_HEADER] = token;
  // A plain read src/early.ts already started (Firefox and WebKit's first load): the same request,
  // sent while the app's code loaded, with the ticket it got then (lib/earlyReads.ts).
  const plainRead = method === "GET" && token === null && body === undefined;
  const early = plainRead ? takeEarlyRead(API_BASE + path) : undefined;
  // Chromium hands this request the preload index.html asked for, if any (earlyReads.ts).
  if (plainRead) notePreloadUsed(API_BASE + path);
  const ticket = early ? early.ticket : requestTicket();
  const response = await (early
    ? untilAborted(early.response, init.signal)
    : deps.fetch(API_BASE + path, fetchInit(method, headers, body, init.signal)));
  noteServerBuild(response.headers.get(BUILD_HEADER));
  return { response, ticket };
}

function fetchInit(method: string, headers: Record<string, string>, body: string | undefined, signal: AbortSignal | undefined): RequestInit {
  return {
    method,
    headers,
    body,
    credentials: "same-origin",
    // fetch can't follow a login proxy's redirect to another address; see onLoginRedirect.
    redirect: "manual",
    cache: "no-store",
    signal,
  };
}

/**
 * The first load is done (main.tsx): the reads src/early.ts started that it didn't take are
 * dropped, and Chromium's preloaded reads it never made are used up, their answers thrown away
 * (lib/earlyReads.ts). So no later request, after an error or a navigation, gets an old answer.
 * Using up a preload sends nothing: the browser already has its answer.
 */
export function endFirstLoad(deps: ApiDeps = browserDeps()): void {
  dropEarlyReads();
  for (const url of unusedPreloads()) {
    // Exactly the app's own read (send), or the browser wouldn't match it to the preload.
    deps.fetch(url, fetchInit("GET", { Accept: "application/json" }, undefined, undefined)).then(
      (response) => void response.body?.cancel().catch(() => undefined),
      () => undefined,
    );
  }
}

async function readResponse<T>({ response, ticket }: Sent, method: string, init: ApiRequestInit, deps: ApiDeps): Promise<T> {
  if (response.type === "opaqueredirect") {
    // An action (POST, PUT, DELETE) never reloads: the user would lose what they typed. Its form
    // shows the error with a "Sign in again" link (components/ActionError.tsx).
    if (method !== "GET" || init.forAction) {
      throw new ApiError(
        0,
        "Your login has expired, so this wasn't saved. Sign in again, then try again.",
        LOGIN_REDIRECT,
      );
    }
    const reloading = deps.onLoginRedirect();
    throw new ApiError(
      0,
      reloading
        ? "Your login has expired. Reloading the page so you can sign in again."
        : "Act-CI's address answered with a redirect, usually to a login page. Reload the page to sign in again.",
      LOGIN_REDIRECT,
    );
  }
  if (!response.ok) throw handleError(await toApiError(response), ticket);
  const data = response.status === 204 ? undefined : await readJson(response);
  // The server took this tab's login. A request sent before the login ended can still answer
  // afterwards, but its ticket is older than the 401's, so it changes nothing (auth.ts).
  noteSignedIn(ticket);
  init.onTicket?.(ticket);
  return data as T;
}

/**
 * The body's JSON. A 200 that isn't JSON comes from something in front of Act-CI (a proxy's login
 * or error page) or was cut off: say so in plain words, never the parser's message.
 */
async function readJson(response: Response): Promise<unknown> {
  try {
    return await response.json();
  } catch (failure) {
    // WebKit throws a DOMException named SyntaxError, the others a SyntaxError. Anything else (the
    // connection broke, an abort) stays as it is.
    if ((failure as { name?: unknown } | null)?.name !== "SyntaxError") throw failure;
    const page = (response.headers.get("Content-Type") ?? "").toLowerCase().includes("text/html");
    throw new ApiError(
      response.status,
      page
        ? "Act-CI's address answered with a web page instead of Act-CI's data, often a proxy's login page. Reload the page to sign in again, then try again."
        : "Act-CI's answer couldn't be read: it may have been cut off on the way. Try again.",
      NOT_JSON,
    );
  }
}

/**
 * Signs the tab out for 401 login_required, and stops the app for 403 access_refused (auth.ts),
 * unless a request sent later has already answered (its answer wins).
 */
function handleError(error: ApiError, ticket: number): ApiError {
  if (!failureIsCurrent(ticket)) return error;
  if (error.status === 401 && error.code === LOGIN_REQUIRED) {
    setCsrfToken(null);
    noteSignedOut(ticket);
  } else if (error.status === 403 && error.code === ACCESS_REFUSED) {
    setCsrfToken(null);
    blockApp({ code: ACCESS_REFUSED, message: error.message }, ticket);
  }
  return error;
}

// ---- Checking whether the login is back (auth.ts) ----

/** Events that come together (focus and visibilitychange) share one probe. */
export const PROBE_MIN_INTERVAL_MS = 2_000;
let probing: Promise<boolean> | null = null;
let lastProbe = Number.NEGATIVE_INFINITY;

/**
 * GET /session once, even while signed out or blocked: true when it worked, which leaves that
 * state (and keeps its new CSRF token). Calls within 2 s of the last one, or during one, share
 * its answer, unless `force` (a button the user pressed). Never reloads the page.
 */
export function probeSession(
  options: { force?: boolean; now?: number } = {},
  deps: ApiDeps = browserDeps(),
): Promise<boolean> {
  const now = options.now ?? Date.now();
  if (probing) return probing;
  if (!options.force && Math.abs(now - lastProbe) < PROBE_MIN_INTERVAL_MS) return Promise.resolve(!isSignedOut());
  lastProbe = now;
  probing = loadSession(deps, { forAction: true, probe: true })
    .then(
      () => true,
      () => false,
    )
    .finally(() => {
      probing = null;
    });
  return probing;
}

// ---- The CSRF token (memory only) ----

export type AdminSession = ApiSchema<"AdminSession">;

let csrf: string | null = null;
let csrfTicket = 0;
let csrfLoading: Promise<string> | null = null;
const csrfListeners = new Set<() => void>();

export function currentCsrfToken(): string | null {
  return csrf;
}

export function setCsrfToken(token: string | null): void {
  if (token === csrf) return;
  csrf = token;
  for (const listener of [...csrfListeners]) listener();
}

/** The current token, for a real form that posts to the server (logout, backup download). */
export function useCsrfToken(): string | null {
  return useSyncExternalStore(
    (listener) => {
      csrfListeners.add(listener);
      return () => csrfListeners.delete(listener);
    },
    currentCsrfToken,
    currentCsrfToken,
  );
}

/** GET /session, keeping its CSRF token. */
export async function loadSession(
  deps: ApiDeps = browserDeps(),
  init: { signal?: AbortSignal; forAction?: boolean; probe?: boolean } = {},
): Promise<AdminSession> {
  let ticket = 0;
  const session = await apiRequest<AdminSession>("/session", { ...init, onTicket: (t) => (ticket = t) }, deps);
  // An older /session answering late never replaces a newer answer's token.
  if (successIsCurrent(ticket) && ticket >= csrfTicket) {
    csrfTicket = ticket;
    setCsrfToken(session.csrf_token);
  }
  return session;
}

function csrfToken(deps: ApiDeps, signal?: AbortSignal): Promise<string> {
  signal?.throwIfAborted();
  return csrf !== null ? Promise.resolve(csrf) : freshCsrfToken(deps, null);
}

/**
 * A token other than `stale`: the current one if something already replaced it, else a new one
 * from /session. Requests that fail together share one /session request.
 */
function freshCsrfToken(deps: ApiDeps, stale: string | null): Promise<string> {
  if (csrf !== null && csrf !== stale) return Promise.resolve(csrf);
  csrfLoading ??= loadSession(deps, { forAction: true })
    .then((session) => session.csrf_token)
    .finally(() => {
      csrfLoading = null;
    });
  return csrfLoading;
}

/** For tests only. */
export function resetCsrfState(): void {
  csrf = null;
  csrfTicket = 0;
  csrfLoading = null;
  probing = null;
  lastProbe = Number.NEGATIVE_INFINITY;
}

async function toApiError(response: Response): Promise<ApiError> {
  let detail = `Request failed (${response.status})`;
  let code: string | null = null;
  let fields: unknown;
  try {
    const data: unknown = await response.json();
    if (data && typeof data === "object") {
      const record = data as Record<string, unknown>;
      if (typeof record.detail === "string") detail = record.detail;
      if (typeof record.code === "string") code = record.code;
      fields = record.fields;
    }
  } catch {
    // Not JSON: keep the generic message.
  }
  return new ApiError(response.status, detail, code, fields);
}
