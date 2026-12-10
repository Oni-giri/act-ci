// The admin pages' queries and address parameters: the small part routes.tsx needs to preload a
// page's data on hover (it's in the first load). Hooks, actions and formatting are in admin.ts,
// which only the pages load.

import { apiQuery, getQuery, polling } from "./data";
import type { ApiOk } from "./api";

export const tokensQuery = getQuery("/admin/api/tokens");
export const backupQuery = getQuery("/admin/api/backup");
export const githubQuery = getQuery("/admin/api/github");

// ---- Activity ----

export const ACTIVITY_DEFAULT_LIMIT = 200;
export const ACTIVITY_MAX_LIMIT = 1000;
export const ACTIVITY_POLL_MS = 30_000;
export type ActivityView = "table" | "feed";

export interface ActivityParams {
  limit: number;
  offset: number;
  view: ActivityView;
}

export function intParam(raw: string | null, fallback: number, min: number, max: number): number {
  if (raw === null || !/^\d{1,16}$/.test(raw.trim())) return fallback;
  return Math.min(max, Math.max(min, Number(raw.trim())));
}

/** `limit`, `offset` and `view` from the address, clamped to what the server accepts. */
export function activityParams(search: URLSearchParams): ActivityParams {
  return {
    limit: intParam(search.get("limit"), ACTIVITY_DEFAULT_LIMIT, 1, ACTIVITY_MAX_LIMIT),
    offset: intParam(search.get("offset"), 0, 0, Number.MAX_SAFE_INTEGER),
    view: search.get("view") === "feed" ? "feed" : "table",
  };
}

export function activityQuery(limit: number, offset: number) {
  return polling(
    apiQuery<ApiOk<"/admin/api/activity">>(`/activity?limit=${limit}&offset=${offset}`),
    ACTIVITY_POLL_MS,
  );
}

// ---- Impact ----

export const IMPACT_DEFAULT_DAYS = 30;

/** `days` from the address; the server answers with the default for a period it doesn't offer. */
export function impactDays(search: URLSearchParams): number {
  return intParam(search.get("days"), IMPACT_DEFAULT_DAYS, 0, 100_000);
}

export function impactQuery(days: number) {
  return apiQuery<ApiOk<"/admin/api/impact">>(`/impact?days=${days}`);
}
