// The only code that talks to /admin/api. Pages never call it directly; they use the data hooks
// in data.ts (rule 6 of the frontend plan).

import { browser } from "./browser";
import { BUILD_HEADER, noteServerBuild } from "./build";

export const API_BASE = "/admin/api";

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
  const headers: Record<string, string> = { Accept: "application/json" };
  let body: string | undefined;
  if (init.body !== undefined) {
    headers["Content-Type"] = "application/json";
    body = JSON.stringify(init.body);
  }
  const method = init.method ?? "GET";
  const response = await deps.fetch(API_BASE + path, {
    method,
    headers,
    body,
    credentials: "same-origin",
    // fetch can't follow a login proxy's redirect to another address; see onLoginRedirect.
    redirect: "manual",
    cache: "no-store",
    signal: init.signal,
  });
  if (response.type === "opaqueredirect") {
    // An action (POST, PUT, DELETE) never reloads: the user would lose what they typed. Its form
    // shows the error with a "Sign in again" link (components/ActionError.tsx).
    if (method !== "GET") {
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
  noteServerBuild(response.headers.get(BUILD_HEADER));
  if (!response.ok) throw await toApiError(response);
  if (response.status === 204) return undefined as T;
  return (await response.json()) as T;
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
