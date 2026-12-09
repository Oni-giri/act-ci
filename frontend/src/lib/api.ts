// The only code that talks to /admin/api. Pages never call it directly; they use the data hooks
// in data.ts (rule 6 of the frontend plan).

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
  /** Called when a login proxy (such as Umbrel's) redirects: a full load shows its login page. */
  onLoginRedirect: () => void;
}

const browserDeps = (): ApiDeps => ({
  fetch: (...args) => globalThis.fetch(...args),
  onLoginRedirect: () => window.location.reload(),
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
  const response = await deps.fetch(API_BASE + path, {
    method: init.method ?? "GET",
    headers,
    body,
    credentials: "same-origin",
    // fetch can't follow a login proxy's redirect to another address; see onLoginRedirect.
    redirect: "manual",
    cache: "no-store",
    signal: init.signal,
  });
  if (response.type === "opaqueredirect") {
    deps.onLoginRedirect();
    throw new ApiError(0, "Your login has expired.", "login_redirect");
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
