// @vitest-environment jsdom
// The Repositories, Limits and Schedules pages (ACT-48) against a fake admin API.
import { QueryClientProvider, type QueryClient } from "@tanstack/react-query";
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { createMemoryRouter, Outlet, RouterProvider, type RouteObject } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError, resetCsrfState } from "../../lib/api";
import { resetAppBlock } from "../../lib/auth";
import { LinkProvider } from "../../lib/links";
import { AppRoutesProvider } from "../../lib/nav";
import { createQueryClient } from "../../lib/queryClient";
import { followServer, initialRepoForm, repoFormBody, repoFormProblems, repoServerProblem } from "../../lib/repoForm";
import {
  formatBytes,
  formatCpus,
  formatUtc,
  parseLimits,
  parseWhole,
  repoIdParam,
  scheduleBody,
  splitNetworks,
  type Repo,
  type Repos,
} from "../../lib/repos";
import { createRouterLink } from "../../lib/routerLink";
import { resetToasts, toastItems } from "../../lib/toasts";
import { Component as LimitsPage } from "./RepoLimits";
import { Component as ReposPage } from "./Repos";
import { Component as SchedulesPage } from "./RepoSchedules";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const SECRET = "s3cr3t-never-kept-anywhere";
const TOKEN = "github_pat_NEVERKEPT0123456789";

const REPO: Repo = {
  id: 7,
  name: "api",
  color: "sky",
  git_url: "https://github.com/example/api.git",
  credential_type: "token",
  has_credential: true,
  default_image: "ghcr.io/catthehacker/ubuntu:act-latest",
  timeout_seconds: 1800,
  allow_dind: false,
  reuse_max_age_hours: 0,
  max_active_runs: null,
  queue_priority: 2,
  cancel_outdated_branches: true,
  default_branch: "main",
  secret_keys: ["NPM_TOKEN", "DEPLOY"],
  default_branch_secret_keys: ["DEPLOY"],
  job_allowed_networks: ["10.0.5.0/24"],
  runner_build: "fail",
  default_ram_mb: 2048,
  default_cpus: 1.5,
  updated_at: "2026-12-10T00:00:00.000000Z",
};

function repos(overrides: Partial<Repos> = {}): Repos {
  return {
    repos: [REPO, { ...REPO, id: 9, name: "web", color: "pink", credential_type: "global", has_credential: false, secret_keys: [], default_branch_secret_keys: [] }],
    git_connection: { configured: true, type: "token", updated_at: null },
    slots: [
      { slot_id: "slot-0", state: "busy", detail: "Running a workflow", run_id: "run_abc" },
      { slot_id: "slot-1", state: "unavailable", detail: "Failed a health check", run_id: null },
    ],
    defaults: {
      default_image: "ghcr.io/catthehacker/ubuntu:act-latest",
      timeout_seconds: 1800,
      max_timeout_seconds: 86400,
      max_reuse_hours: 168,
      max_active_runs_limit: 1000,
      priority_min: -10,
      priority_max: 10,
      allow_dind_jobs: false,
      server_job_networks: [],
    },
    dependency_cache: { saved_bytes: 4096, max_bytes: 10 * 1024 * 1024, problem: null },
    ...overrides,
  };
}

const LIMITS = {
  repo_id: 7,
  limits: {
    repo: "api",
    default_ram_mb: 2048,
    default_cpus: 1.5,
    workflows: [{ workflow: ".github/workflows/ci.yml", ram_mb: 1024, cpus: null, updated_at: "x" }],
    server: { enforced: true, ram_budget_mb: 8192, cpu_budget: 4, default_run_ram_mb: 4096, default_run_cpus: 2 },
    order: ["request", "workflow", "repo", "default"],
  },
  suggestions: [
    {
      workflow: ".github/workflows/ci.yml", event: "push", target: "workflow", runs: 12, runs_needed: 0, peak_mb: 1000,
      suggested_ram_mb: 1300, ready: true, over_budget: false, current_ram_mb: 1024, current_source: "workflow",
      same_as_current: false, oom_runs: 1, oom_max_limit_mb: 1500, oom_warning: true,
    },
    {
      workflow: null, event: "push", target: "repo", runs: 3, runs_needed: 7, peak_mb: 900, suggested_ram_mb: null,
      ready: false, over_budget: false, current_ram_mb: 2048, current_source: "repo", same_as_current: false,
      oom_runs: 0, oom_max_limit_mb: null, oom_warning: false,
    },
  ],
  suggestion_min_runs: 10,
  suggestion_headroom_pct: 30,
};

const SCHEDULE = {
  id: 3, repo: "api", cron: "0 3 * * *", ref: "main", workflow: null, event: null, enabled: true,
  next_run_at: "2026-12-11T03:00:00.000000Z", last_run_at: "2026-12-10T03:00:01.000000Z", last_run_id: "run_s1",
  last_result: null, created_at: "x", updated_at: "u1",
};

const SCHEDULES = {
  repo_id: 7, repo_name: "api", default_ref: "trunk", schedules: [SCHEDULE], min_interval_minutes: 10, max_schedules: 20,
  draining: true,
};

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });

type Handler = (url: string, init: RequestInit & { body?: string }) => Response | Promise<Response> | undefined;
let handler: Handler;
let calls: { method: string; url: string; body: unknown }[];
let root: Root | null = null;
let container: HTMLElement | null = null;

function server(extra: Handler = () => undefined) {
  calls = [];
  handler = extra;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init: RequestInit & { body?: string } = {}) => {
      const method = init.method ?? "GET";
      calls.push({ method, url, body: init.body ? JSON.parse(init.body) : undefined });
      const own = await handler(url, init);
      if (own) return own;
      if (url.endsWith("/session")) return json({ csrf_token: "t", password_login: false, version: "1", build_id: null });
      if (url.endsWith("/shell")) return json({ repos: [], counts: { runs: 0, needs_you: 0, needs_you_failed: false, repos: 0, active_tokens: 0, blocked_requests: 0 } });
      if (url.endsWith("/admin/api/repos") && method === "GET") return json(repos());
      if (url.endsWith("/repos/7/limits") && method === "GET") return json(LIMITS);
      if (url.endsWith("/repos/7/schedules") && method === "GET") return json(SCHEDULES);
      return json({ detail: "Not Found", code: "not_found" }, 404);
    }),
  );
}

const routes: RouteObject[] = [
  {
    path: "/",
    Component: Outlet,
    children: [
      { path: "repos", Component: ReposPage },
      { path: "repos/:repoId/limits", Component: LimitsPage },
      { path: "repos/:repoId/schedules", Component: SchedulesPage },
      { path: "runs/:runId", Component: () => <h1>Run page</h1> },
    ],
  },
];

async function render(initial: string) {
  const client = createQueryClient();
  const router = createMemoryRouter(routes, { initialEntries: [initial] });
  const Link = createRouterLink(routes, async () => {});
  container = document.createElement("div");
  document.body.append(container);
  root = createRoot(container);
  await act(async () =>
    root!.render(
      <QueryClientProvider client={client}>
        <LinkProvider component={Link}>
          <AppRoutesProvider routes={routes}>
            <RouterProvider router={router} />
          </AppRoutesProvider>
        </LinkProvider>
      </QueryClientProvider>,
    ),
  );
  await settle();
  return { view: container, router, client };
}

const settle = async (ms = 0) => {
  for (let i = 0; i < 5; i++) await act(async () => vi.advanceTimersByTimeAsync(ms / 5));
};

function byLabel<T extends HTMLElement = HTMLInputElement>(view: HTMLElement, text: string): T {
  const label = [...view.querySelectorAll("label")].find((l) => l.textContent?.trim().startsWith(text));
  if (!label) throw new Error(`no label ${text}`);
  const el = (label.htmlFor ? view.querySelector(`#${CSS.escape(label.htmlFor)}`) : label.querySelector("input")) as T | null;
  if (!el) throw new Error(`no control for ${text}`);
  return el;
}

async function type(el: HTMLInputElement | HTMLTextAreaElement | HTMLSelectElement, value: string) {
  const proto = el instanceof HTMLTextAreaElement ? HTMLTextAreaElement : el instanceof HTMLSelectElement ? HTMLSelectElement : HTMLInputElement;
  await act(async () => {
    Object.getOwnPropertyDescriptor(proto.prototype, "value")!.set!.call(el, value);
    el.dispatchEvent(new Event(el instanceof HTMLSelectElement ? "change" : "input", { bubbles: true }));
  });
}

async function click(el: Element) {
  await act(async () => (el as HTMLElement).click());
  await settle();
}

function button(view: HTMLElement, text: string | RegExp): HTMLButtonElement {
  const found = [...view.querySelectorAll("button")].find((b) =>
    typeof text === "string" ? b.textContent?.trim() === text || b.getAttribute("aria-label") === text : text.test(b.textContent ?? ""),
  );
  if (!found) throw new Error(`no button ${text}`);
  return found;
}

/** Off while an action runs: aria-disabled, never disabled (a disabled button loses the focus). */
const isOff = (el: HTMLButtonElement) => el.getAttribute("aria-disabled") === "true" && !el.disabled;

const sent = (method: string, suffix: string) => calls.filter((c) => c.method === method && c.url.endsWith(suffix));

/**
 * Everything the query and mutation caches hold, as text. Functions are called, since
 * JSON.stringify would silently drop them (and a function can hold a secret in its closure).
 */
function cachedText(client: QueryClient): string {
  const reveal = (value: unknown): unknown =>
    typeof value === "function"
      ? reveal((value as () => unknown)())
      : Array.isArray(value)
        ? value.map(reveal)
        : value && typeof value === "object"
          ? Object.fromEntries(Object.entries(value).map(([k, v]) => [k, reveal(v)]))
          : value;
  const queries = client.getQueryCache().getAll().map((q) => q.state.data);
  const mutations = client
    .getMutationCache()
    .getAll()
    .map((m) => [reveal(m.state.variables), m.state.data, String(m.state.error)]);
  return JSON.stringify([queries, mutations, { ...localStorage }, { ...sessionStorage }]);
}

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "setInterval", "clearInterval", "Date"] });
  vi.setSystemTime(new Date("2026-12-10T12:00:00Z"));
  localStorage.clear();
  sessionStorage.clear();
  server();
});

afterEach(async () => {
  if (root) await act(async () => root!.unmount());
  container?.remove();
  root = null;
  container = null;
  resetToasts();
  resetCsrfState();
  resetAppBlock();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

// ---- Pure helpers ----

describe("helpers", () => {
  it("formats sizes, times and CPUs", () => {
    expect([formatBytes(512), formatBytes(4096), formatBytes(10 * 1024 * 1024), formatBytes(3 * 1024 ** 4)]).toEqual([
      "512 B", "4.0 KB", "10.0 MB", "3072.0 GB",
    ]);
    expect(formatUtc("2026-12-11T03:00:00.000000Z")).toBe("2026-12-11 03:00 UTC");
    expect(formatUtc(null)).toBeNull();
    expect([formatCpus(1.5), formatCpus(2), formatCpus(0.1 + 0.2)]).toEqual(["1.5", "2", "0.3"]);
  });

  it("reads numbers, limits, networks and ids", () => {
    expect([parseWhole(""), parseWhole(" 12 "), parseWhole("1.5"), parseWhole("x")]).toEqual([null, 12, "invalid", "invalid"]);
    expect(parseLimits("", "")).toEqual({ ram_mb: null, cpus: null });
    expect(parseLimits("2048", "1.5")).toEqual({ ram_mb: 2048, cpus: 1.5 });
    expect(parseLimits("2.5", "")).toEqual({ problem: "RAM must be a whole number of MB, or blank" });
    expect(parseLimits("", "lots")).toEqual({ problem: "CPUs must be a number, or blank" });
    expect(splitNetworks(" 10.0.0.1\n10.1.0.0/16, 192.168.1.2 ")).toEqual(["10.0.0.1", "10.1.0.0/16", "192.168.1.2"]);
    expect([repoIdParam("7"), repoIdParam("0"), repoIdParam("abc"), repoIdParam(undefined), repoIdParam("7x")]).toEqual([
      "7", null, null, null, null,
    ]);
    expect(scheduleBody({ cron: " 0 3 * * * ", ref: " main ", workflow: " ", event: "", enabled: false })).toEqual({
      cron: "0 3 * * *", ref: "main", workflow: null, event: null, enabled: false,
    });
  });
});

describe("the repository form's body", () => {
  const data = repos();
  it("adds with every field and the server's defaults", () => {
    const form = { ...initialRepoForm(data, null), name: "new", git_url: "https://x/y.git", secrets_text: "A=1" };
    expect(form.default_image).toBe(data.defaults.default_image);
    expect(form.timeout_seconds).toBe("1800");
    const result = repoFormBody(form, form, null, false);
    expect(result).toEqual({
      body: expect.objectContaining({ name: "new", credential_type: "global", credential_value: "", allow_dind: false,
        secrets_text: "A=1", max_active_runs: null, queue_priority: 0, reuse_max_age_hours: 0, default_branch: null,
        job_allowed_networks: [], runner_build: "off", timeout_seconds: 1800 }),
    });
  });

  it("an edit sends only what was changed, so changes made elsewhere stay", () => {
    const base = initialRepoForm(data, REPO);
    expect(repoFormBody(base, base, REPO, false)).toEqual({ body: {} });
    expect(repoFormBody({ ...base, timeout_seconds: "900" }, base, REPO, false)).toEqual({ body: { timeout_seconds: 900 } });
  });

  it("leaves out a blank credential, so the saved one stays", () => {
    const form = initialRepoForm(data, REPO);
    expect(form.credential_value).toBe("");
    const result = repoFormBody({ ...form, credential_value: "   " }, form, REPO, false);
    expect(result).toEqual({ body: {} });
    const typed = repoFormBody({ ...form, credential_value: TOKEN }, form, REPO, false);
    expect(typed).toEqual({ body: { credential_type: "token", credential_value: TOKEN } });
    // A new type goes with its value (the server refuses a blank one for token or deploy key).
    expect(repoFormBody({ ...form, credential_type: "global" }, form, REPO, false)).toEqual({ body: { credential_type: "global" } });
  });

  it("sends the tick boxes and Replace only when secrets are saved, and Docker only when allowed", () => {
    const base = initialRepoForm(data, REPO);
    expect(repoFormBody({ ...base, replace_secrets: true }, base, REPO, false)).toEqual({
      body: { replace_secrets: true, secrets_text: "", default_branch_secrets_text: "" },
    });
    expect(repoFormBody({ ...base, marks: [] }, base, REPO, false)).toEqual({ body: { default_branch_secret_keys: [] } });
    expect(repoFormBody({ ...base, allow_dind: true }, base, REPO, false)).toEqual({ body: {} });
    expect(repoFormBody({ ...base, allow_dind: true }, base, REPO, true)).toEqual({ body: { allow_dind: true } });
    const bare = { ...REPO, secret_keys: [], default_branch_secret_keys: [] };
    const bareBase = initialRepoForm(data, bare);
    expect(repoFormBody({ ...bareBase, replace_secrets: true, marks: ["X"], secrets_text: "A=1" }, bareBase, bare, true)).toEqual({
      body: { secrets_text: "A=1" },
    });
  });

  it("refuses a credential for the account connection or a public repository, instead of dropping it", () => {
    for (const credential_type of ["global", "none"] as const) {
      const form = { ...initialRepoForm(repos(), null), name: "n", git_url: "https://x/y.git", credential_type, credential_value: TOKEN };
      const result = repoFormBody(form, initialRepoForm(repos(), null), null, false);
      expect(result).toEqual({ problem: "Only a per-repo token or deploy key saves a credential: choose one, or clear the credential secret" });
      const edit = repoFormBody({ ...initialRepoForm(repos(), REPO), credential_type, credential_value: TOKEN }, initialRepoForm(repos(), REPO), REPO, false);
      expect("problem" in edit).toBe(true);
      expect(JSON.stringify(edit)).not.toContain(TOKEN);
    }
    const blank = repoFormBody({ ...initialRepoForm(repos(), REPO), credential_type: "none", credential_value: "  " }, initialRepoForm(repos(), REPO), REPO, false);
    expect(blank).toEqual({ body: { credential_type: "none" } });
  });

  it("sends null to clear, and refuses what isn't a whole number", () => {
    const repo = { ...REPO, max_active_runs: 3 };
    const base = initialRepoForm(data, repo);
    const form = { ...base, max_active_runs: "", default_branch: " ", job_allowed_networks: "" };
    expect(repoFormBody(form, base, repo, false)).toEqual({
      body: { max_active_runs: null, default_branch: null, job_allowed_networks: [] },
    });
    expect(repoFormBody({ ...form, timeout_seconds: "" }, base, repo, false)).toEqual({ problem: "Enter a run timeout in seconds" });
    expect(repoFormBody({ ...form, queue_priority: "1.5" }, base, repo, false)).toEqual({ problem: "Priority must be a whole number" });
    expect(repoFormBody({ ...form, timeout_seconds: "2GB" }, base, repo, false)).toEqual({
      problem: "Run timeout must be a whole number of seconds",
    });
  });

  it("follows the server's changes only in fields that weren't changed", () => {
    const base = initialRepoForm(data, REPO);
    const server = initialRepoForm(data, { ...REPO, name: "api2", timeout_seconds: 60, default_branch_secret_keys: [] });
    const next = followServer({ ...base, timeout_seconds: "900", secrets_text: "A=1" }, base, server);
    expect(next).toEqual({ ...server, timeout_seconds: "900", secrets_text: "A=1" });
  });
});

// ---- Repositories page ----

describe("Repositories", () => {
  it("shows slots, the Git connection, the repositories and the cache", async () => {
    const { view } = await render("/repos");
    expect(document.title).toBe("Repositories · Act-CI");
    const slots = view.querySelectorAll('ul[aria-label="Runner slots"] li');
    expect([...slots].map((s) => s.getAttribute("data-slot-state"))).toEqual(["busy", "unavailable"]);
    expect(slots[0]!.querySelector("a")!.getAttribute("href")).toBe("/runs/run_abc");
    expect(slots[1]!.textContent).toContain("Failed a health check");
    expect(view.textContent).toContain("Connected · token");
    const rows = view.querySelectorAll('section[aria-label="Configured repositories"] tbody tr');
    expect(rows).toHaveLength(2);
    expect(rows[0]!.textContent).toContain("2 key(s) · 1 default branch only");
    expect(rows[0]!.textContent).toContain("priority +2");
    expect(rows[0]!.textContent).toContain("builds image");
    expect(rows[1]!.textContent).toContain("0 keys");
    expect(view.textContent).toContain("4.0 KB of 10.0 MB");
    expect(view.querySelector("h2")!.textContent).toBe("Git account connection");
    // Real links: Edit, Limits, Schedules.
    const links = [...rows[0]!.querySelectorAll("a")].map((a) => a.getAttribute("href"));
    expect(links).toEqual(["/repos?edit=7", "/repos/7/limits", "/repos/7/schedules"]);
    // The Docker switch is hidden when the server doesn't allow it; Replace needs saved secrets.
    expect(view.textContent).not.toContain("Allow Docker inside workflow jobs");
    expect(view.textContent).not.toContain("Replace existing secrets");
  });

  it("shows the Docker switch only if the server allows it", async () => {
    server((url, init) => (url.endsWith("/admin/api/repos") && (init.method ?? "GET") === "GET" ? json(repos({ defaults: { ...repos().defaults, allow_dind_jobs: true } })) : undefined));
    const { view } = await render("/repos");
    expect(view.textContent).toContain("Allow Docker inside workflow jobs");
    // The risk is spelled out next to the switch.
    const risk = view.querySelector(".act-rp-risk")!.textContent!;
    expect(risk).toContain("can probably take over the server");
    expect(risk).toContain("master key");
    expect(risk).toContain("every repository's secrets");
  });

  it("shows a slot's reason as text, never as HTML", async () => {
    const detail = '<img src=x onerror="alert(1)"> & <b>down</b>';
    server((url, init) =>
      url.endsWith("/admin/api/repos") && (init.method ?? "GET") === "GET"
        ? json(repos({ slots: [{ slot_id: "slot-0", state: "unavailable", detail, run_id: null }] }))
        : undefined,
    );
    const { view } = await render("/repos");
    const slot = view.querySelector('ul[aria-label="Runner slots"] li')!;
    expect(slot.textContent).toContain(detail);
    expect(slot.querySelector("img, b")).toBeNull();
  });

  it("hides the cache when it's off, and says so when the list is empty", async () => {
    server((url, init) => (url.endsWith("/admin/api/repos") && (init.method ?? "GET") === "GET" ? json(repos({ repos: [], dependency_cache: null })) : undefined));
    const { view } = await render("/repos");
    expect(view.textContent).not.toContain("Dependency cache");
    expect(view.textContent).toContain("No repositories configured yet.");
  });

  it("edits with ?edit=, keeps a blank credential, and clears secrets after saving", async () => {
    server((url, init) =>
      init.method === "PUT" && url.endsWith("/repos/7") ? json({ ...REPO, secret_keys: ["A", "DEPLOY", "NPM_TOKEN"] }) : undefined,
    );
    const { view, router, client } = await render("/repos?edit=7");
    expect(view.textContent).toContain("Edit repository · api");
    expect(byLabel(view, "Repository name").value).toBe("api");
    expect(byLabel<HTMLTextAreaElement>(view, "Credential secret").placeholder).toBe("Leave blank to keep existing encrypted credential");
    // Saved secret names, never values; Replace shows because some are saved.
    expect(view.textContent).toContain("Stored keys: NPM_TOKEN, DEPLOY.");
    expect(view.textContent).toContain("Replace existing secrets");
    const deploy = [...view.querySelectorAll<HTMLInputElement>('[role="group"] input[type="checkbox"]')];
    expect(deploy.map((c) => c.checked)).toEqual([false, true]);
    await type(byLabel<HTMLTextAreaElement>(view, "Workflow secrets"), `A=${SECRET}`);
    await click(button(view, "Save changes"));
    const [put] = sent("PUT", "/repos/7");
    expect(put!.body).toEqual({ secrets_text: `A=${SECRET}` });
    expect(router.state.location.pathname + router.state.location.search).toBe("/repos");
    expect(toastItems().map((t) => t.message)).toContain("Repository updated");
    // Nothing typed is kept: not on screen, not in the caches, not in browser storage.
    await settle(10);
    expect(view.textContent).toContain("Add repository");
    expect(byLabel<HTMLTextAreaElement>(view, "Workflow secrets").value).toBe("");
    expect(cachedText(client)).not.toContain(SECRET);
    expect(JSON.stringify({ ...localStorage }) + JSON.stringify({ ...sessionStorage })).not.toContain(SECRET);
  });

  it("keeps what was typed when saving fails, and never puts it in a cache", async () => {
    server((url, init) =>
      init.method === "POST" && url.endsWith("/admin/api/repos")
        ? json({ detail: "Workflow secrets, line 1: expected KEY=VALUE", code: "invalid_request" }, 422)
        : undefined,
    );
    const { view, client } = await render("/repos");
    await type(byLabel(view, "Repository name"), "new");
    await type(byLabel(view, "Git clone URL"), "https://x/y.git");
    const token = view.querySelector<HTMLInputElement>('input[type="radio"][value="token"]')!;
    await click(token);
    await type(byLabel<HTMLTextAreaElement>(view, "Credential secret"), TOKEN);
    await type(byLabel<HTMLTextAreaElement>(view, "Workflow secrets"), SECRET);
    await click(button(view, "Save repository"));
    expect(sent("POST", "/admin/api/repos")).toHaveLength(1);
    expect(view.querySelector('[role="alert"]')!.textContent).toContain("Workflow secrets, line 1: expected KEY=VALUE");
    expect(byLabel<HTMLTextAreaElement>(view, "Credential secret").value).toBe(TOKEN);
    expect(byLabel<HTMLTextAreaElement>(view, "Workflow secrets").value).toBe(SECRET);
    expect(byLabel(view, "Repository name").value).toBe("new");
    expect(cachedText(client)).not.toContain(SECRET);
    expect(cachedText(client)).not.toContain(TOKEN);
    expect(JSON.stringify({ ...localStorage }) + JSON.stringify({ ...sessionStorage })).not.toContain(TOKEN);
  });

  it("checks numbers before sending anything", async () => {
    const { view } = await render("/repos");
    // Text fields: a browser can't hand back "" for a number it can't read.
    expect(byLabel(view, "Run timeout (seconds)").type).toBe("text");
    await type(byLabel(view, "Max active runs"), "2x");
    await click(button(view, "Save repository"));
    expect(view.textContent).toContain("Max active runs must be a whole number from 1 to 1000, or blank for no limit.");
    // Under its field and linked to it; the first field with a problem (the empty name) has the focus.
    const max = byLabel(view, "Max active runs");
    expect(max.getAttribute("aria-invalid")).toBe("true");
    expect(document.getElementById(max.getAttribute("aria-describedby")!.split(" ")[0]!)?.textContent).toMatch(/^Max active runs must/);
    expect(document.activeElement).toBe(byLabel(view, "Repository name"));
    expect(view.textContent).toContain("Enter a repository name.");
    await type(byLabel(view, "Max active runs"), "");
    await type(byLabel(view, "Repository name"), "new");
    await type(byLabel(view, "Git clone URL"), "https://x/y.git");
    await type(byLabel(view, "Run timeout (seconds)"), "");
    await click(button(view, "Save repository"));
    expect(sent("POST", "/admin/api/repos")).toHaveLength(0);
    expect(view.textContent).toContain("Enter a run timeout in seconds");
  });

  it("disables Save while saving, and shows nothing as done before the server answers", async () => {
    let answer: (r: Response) => void = () => {};
    server((url, init) =>
      init.method === "POST" && url.endsWith("/admin/api/repos") ? new Promise<Response>((r) => (answer = r)) : undefined,
    );
    const { view } = await render("/repos");
    await type(byLabel(view, "Repository name"), "new");
    await type(byLabel(view, "Git clone URL"), "https://x/y.git");
    await click(button(view, "Save repository"));
    expect(isOff(button(view, "Saving…"))).toBe(true);
    expect(toastItems()).toHaveLength(0);
    await act(async () => answer(json({ ...REPO, id: 11, name: "new" })));
    await settle();
    expect(toastItems().map((t) => t.message)).toEqual(["Repository saved"]);
    expect(byLabel(view, "Repository name").value).toBe("");
  });

  it("Run HEAD starts a run and opens it", async () => {
    server((url, init) => (init.method === "POST" && url.endsWith("/repos/7/run") ? json({ run_id: "run_new" }) : undefined));
    const { view, router } = await render("/repos");
    await click(button(view, "Run HEAD of api"));
    expect(sent("POST", "/repos/7/run")).toHaveLength(1);
    await settle();
    expect(router.state.location.pathname).toBe("/runs/run_new");
  });

  it("Run HEAD says why it failed", async () => {
    server((url, init) => (init.method === "POST" && url.endsWith("/repos/7/run") ? json({ detail: "Drain mode is on", code: "conflict" }, 409) : undefined));
    const { view, router } = await render("/repos");
    await click(button(view, "Run HEAD of api"));
    expect(router.state.location.pathname).toBe("/repos");
    expect(toastItems().map((t) => t.message)).toEqual(["Couldn't start api: Drain mode is on"]);
  });

  it("removes a repository only after holding, and only once the server confirms", async () => {
    let answer: (r: Response) => void = () => {};
    let removed = false;
    server((url, init) => {
      if (init.method === "DELETE" && url.endsWith("/repos/7")) return new Promise<Response>((r) => (answer = r));
      if (removed && url.endsWith("/admin/api/repos")) return json(repos({ repos: repos().repos.slice(1) }));
      return undefined;
    });
    const { view } = await render("/repos");
    const row = view.querySelector('section[aria-label="Configured repositories"] tbody tr')!;
    const hold = [...row.querySelectorAll("button")].find((b) => b.textContent === "Hold to remove")!;
    await act(async () => hold.dispatchEvent(new KeyboardEvent("keydown", { key: " ", bubbles: true })));
    await settle(600);
    await act(async () => hold.dispatchEvent(new KeyboardEvent("keyup", { key: " ", bubbles: true })));
    expect(sent("DELETE", "/repos/7")).toHaveLength(0); // let go too early
    await act(async () => hold.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true })));
    await settle(1300);
    expect(sent("DELETE", "/repos/7")).toHaveLength(1);
    expect(isOff(button(view, "Removing…"))).toBe(true);
    expect(view.querySelectorAll('section[aria-label="Configured repositories"] tbody tr')).toHaveLength(2);
    removed = true;
    await act(async () => answer(json({ id: 7, name: "api" })));
    await settle();
    expect(view.querySelectorAll('section[aria-label="Configured repositories"] tbody tr')).toHaveLength(1);
    expect(toastItems().map((t) => t.message)).toContain("Repository removed");
  });

  it("saves, keeps or disconnects the Git connection, and clears the typed value", async () => {
    server((url, init) =>
      init.method === "PUT" && url.endsWith("/git-credential")
        ? json({ configured: JSON.parse(init.body!).type !== "none", type: JSON.parse(init.body!).type, updated_at: null })
        : undefined,
    );
    const { view, client } = await render("/repos");
    const value = byLabel<HTMLTextAreaElement>(view, "Token or private key");
    expect(value.placeholder).toBe("Leave blank to keep the saved credential");
    await type(byLabel<HTMLSelectElement>(view, "Credential type"), "deploy_key");
    expect(value.placeholder).toContain("BEGIN OPENSSH");
    await type(value, TOKEN);
    await click(button(view, "Save Git connection"));
    expect(sent("PUT", "/git-credential")[0]!.body).toEqual({ type: "deploy_key", value: TOKEN });
    expect(value.value).toBe("");
    expect(cachedText(client)).not.toContain(TOKEN);
    await type(byLabel<HTMLSelectElement>(view, "Credential type"), "none");
    expect(value.disabled).toBe(true);
    await click(button(view, "Disconnect"));
    expect(sent("PUT", "/git-credential")[1]!.body).toEqual({ type: "none", value: "" });
    expect(toastItems().map((t) => t.message)).toContain("Git connection removed");
  });

  it("clears the dependency cache after holding", async () => {
    server((url, init) => (init.method === "POST" && url.endsWith("/dependency-cache/clear") ? json({ cleared_bytes: 4096 }) : undefined));
    const { view } = await render("/repos");
    const hold = button(view, "Hold to clear cache");
    await act(async () => hold.dispatchEvent(new KeyboardEvent("keydown", { key: " ", bubbles: true })));
    await settle(1300);
    expect(sent("POST", "/dependency-cache/clear")).toHaveLength(1);
    expect(toastItems().map((t) => t.message)).toContain("Cleared 4.0 KB from the dependency cache");
  });

  it("keeps a form being typed in while the list refreshes", async () => {
    const { view } = await render("/repos?edit=7");
    await type(byLabel(view, "Repository name"), "renamed");
    await settle(10_500); // the 10 s poll
    expect(calls.filter((c) => c.method === "GET" && c.url.endsWith("/admin/api/repos")).length).toBeGreaterThan(1);
    expect(byLabel(view, "Repository name").value).toBe("renamed");
  });

  it("follows changes made elsewhere in untouched fields, and saves only what was changed", async () => {
    let current = repos();
    server((url, init) => {
      if (url.endsWith("/admin/api/repos") && (init.method ?? "GET") === "GET") return json(current);
      if (init.method === "PUT" && url.endsWith("/repos/7")) return json(REPO);
      return undefined;
    });
    const { view } = await render("/repos?edit=7");
    await type(byLabel(view, "Run timeout (seconds)"), "900");
    current = repos({ repos: [{ ...REPO, name: "api2", max_active_runs: 2 }, repos().repos[1]!] });
    await settle(10_500);
    expect(byLabel(view, "Repository name").value).toBe("api2");
    expect(byLabel(view, "Max active runs").value).toBe("2");
    expect(byLabel(view, "Run timeout (seconds)").value).toBe("900");
    await click(button(view, "Save changes"));
    expect(sent("PUT", "/repos/7")[0]!.body).toEqual({ timeout_seconds: 900 });
  });

  it("keeps what's typed when the repository is removed elsewhere, and won't save it", async () => {
    let current = repos();
    server((url, init) => (url.endsWith("/admin/api/repos") && (init.method ?? "GET") === "GET" ? json(current) : undefined));
    const { view } = await render("/repos?edit=7");
    await type(byLabel<HTMLTextAreaElement>(view, "Workflow secrets"), `A=${SECRET}`);
    current = repos({ repos: repos().repos.slice(1) });
    await settle(10_500);
    expect(view.textContent).toContain("Edit repository · api");
    expect(view.textContent).toContain("This repository was removed, so these edits can't be saved.");
    expect(byLabel<HTMLTextAreaElement>(view, "Workflow secrets").value).toBe(`A=${SECRET}`);
    expect(isOff(button(view, "Save changes"))).toBe(true);
    await click(button(view, "Save changes"));
    expect(sent("PUT", "/repos/7")).toHaveLength(0);
  });

  it("moves focus to the new form after saving or discarding", async () => {
    server((url, init) =>
      init.method === "PUT" && url.endsWith("/repos/7")
        ? json(REPO)
        : init.method === "POST" && url.endsWith("/admin/api/repos")
          ? json({ ...REPO, id: 11, name: "new" })
          : undefined,
    );
    const { view, router } = await render("/repos?edit=7");
    const save = button(view, "Save changes");
    save.focus();
    await click(save);
    expect(document.activeElement?.textContent).toBe("Add repository");
    await type(byLabel(view, "Repository name"), "new");
    await type(byLabel(view, "Git clone URL"), "https://x/y.git");
    button(view, "Save repository").focus();
    await click(button(view, "Save repository"));
    expect(document.activeElement?.textContent).toBe("Add repository");
    expect(document.activeElement?.tagName).toBe("H2");
    await act(async () => router.navigate("/repos?edit=7"));
    await settle();
    const discard = [...view.querySelectorAll("a")].find((a) => a.textContent === "Discard edits")!;
    discard.focus();
    await click(discard);
    expect(router.state.location.search).toBe("");
    expect(document.activeElement?.textContent).toBe("Add repository");
  });

  it("moves focus to the add form after saving or discarding an edit opened from the table", async () => {
    server((url, init) => (init.method === "PUT" && url.endsWith("/repos/7") ? json(REPO) : undefined));
    const { view, router } = await render("/repos");
    const edit = () => [...view.querySelectorAll("a")].find((a) => a.getAttribute("aria-label") === "Edit api")!;
    edit().focus();
    await click(edit());
    expect(document.activeElement?.textContent).toBe("Edit repository · api");
    await type(byLabel(view, "Queue priority"), "3");
    button(view, "Save changes").focus();
    await click(button(view, "Save changes"));
    expect(sent("PUT", "/repos/7")).toHaveLength(1);
    expect(router.state.location.search).toBe("");
    expect(document.activeElement?.tagName).toBe("H2");
    expect(document.activeElement?.textContent).toBe("Add repository");

    edit().focus();
    await click(edit());
    expect(document.activeElement?.textContent).toBe("Edit repository · api");
    const discard = [...view.querySelectorAll("a")].find((a) => a.textContent === "Discard edits")!;
    discard.focus();
    await click(discard);
    expect(router.state.location.search).toBe("");
    expect(document.activeElement?.tagName).toBe("H2");
    expect(document.activeElement?.textContent).toBe("Add repository");
  });

  it("leaves focus alone when the page first opens on the add form", async () => {
    await render("/repos");
    expect(document.activeElement).toBe(document.body);
  });

  it("runs one removal at a time, and moves focus to the table after one", async () => {
    let answer: (r: Response) => void = () => {};
    let removed = false;
    server((url, init) => {
      if (init.method === "DELETE" && url.endsWith("/repos/9")) return new Promise<Response>((r) => (answer = r));
      if (removed && url.endsWith("/admin/api/repos")) return json(repos({ repos: repos().repos.slice(0, 1) }));
      return undefined;
    });
    const { view } = await render("/repos");
    const rows = () => [...view.querySelectorAll('section[aria-label="Configured repositories"] tbody tr')];
    const hold = [...rows()[1]!.querySelectorAll("button")].find((b) => b.textContent === "Hold to remove")!;
    await act(async () => hold.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true })));
    await settle(1300);
    expect(sent("DELETE", "/repos/9")).toHaveLength(1);
    const other = [...rows()[0]!.querySelectorAll("button")].find((b) => b.textContent === "Hold to remove")!;
    expect(isOff(other)).toBe(true);
    removed = true;
    await act(async () => answer(json({ id: 9, name: "web" })));
    await settle();
    expect(rows()).toHaveLength(1);
    expect(document.activeElement?.textContent).toBe("Configured repositories");
  });

  it("the Git connection's type follows the server while untouched", async () => {
    let current = repos();
    server((url, init) => (url.endsWith("/admin/api/repos") && (init.method ?? "GET") === "GET" ? json(current) : undefined));
    const { view } = await render("/repos");
    expect(byLabel<HTMLSelectElement>(view, "Credential type").value).toBe("token");
    current = repos({ git_connection: { configured: true, type: "deploy_key", updated_at: null } });
    await settle(10_500);
    expect(byLabel<HTMLSelectElement>(view, "Credential type").value).toBe("deploy_key");
    await type(byLabel<HTMLSelectElement>(view, "Credential type"), "none");
    current = repos({ git_connection: { configured: false, type: "none", updated_at: null } });
    await settle(10_500);
    expect(byLabel<HTMLSelectElement>(view, "Credential type").value).toBe("token");
    expect(button(view, "Save Git connection")).toBeTruthy();
  });

  it("an unknown ?edit= adds a new repository instead, and says so", async () => {
    const { view } = await render("/repos?edit=999");
    expect(view.textContent).toContain("Add repository");
    expect(view.textContent).toContain("Repository id=999 wasn't found");
  });
});

// ---- Limits page ----

describe("Limits", () => {
  it("shows how the limit is chosen, the defaults, workflow limits and suggestions", async () => {
    const { view } = await render("/repos/7/limits");
    expect(document.title).toBe("Limits · api · Act-CI");
    expect(view.querySelector("h1")!.textContent).toBe("Limits · api");
    expect(view.textContent).toContain("Enforced");
    expect(view.textContent).toContain("Server budget: 8192 MB RAM and 4 CPUs");
    expect(byLabel(view, "RAM (MB)").value).toBe("2048");
    expect(byLabel(view, "CPUs").value).toBe("1.5");
    expect(view.textContent).toContain("1 set");
    const sg = view.querySelectorAll('section[aria-label="Suggested RAM limits"] tbody tr');
    expect(sg[0]!.textContent).toContain("1 out of memory");
    expect(sg[0]!.textContent).toContain("A run ran out of memory at 1500 MB, so it needs more than that.");
    expect(sg[0]!.textContent).toContain("1024 MB (workflow)");
    expect(sg[1]!.textContent).toContain("needs 7 more");
    expect(sg[1]!.textContent).toContain("all workflows (repository default)");
    expect(sg[1]!.querySelector("button")).toBeNull();
  });

  it("saves and clears repository defaults, and checks numbers first", async () => {
    server((url, init) => (init.method === "PUT" && url.endsWith("/repos/7/limits") ? json(LIMITS) : undefined));
    const { view } = await render("/repos/7/limits");
    expect(byLabel(view, "RAM (MB)").type).toBe("text");
    await type(byLabel(view, "RAM (MB)"), "2GB");
    await click(button(view, "Save repository defaults"));
    expect(view.textContent).toContain("RAM must be a whole number of MB, or blank");
    await type(byLabel(view, "RAM (MB)"), "1024");
    await type(byLabel(view, "CPUs"), "1e");
    await click(button(view, "Save repository defaults"));
    expect(view.textContent).toContain("CPUs must be a number, or blank");
    expect(sent("PUT", "/repos/7/limits")).toHaveLength(0);
    await type(byLabel(view, "RAM (MB)"), "");
    await type(byLabel(view, "CPUs"), "");
    await click(button(view, "Save repository defaults"));
    expect(sent("PUT", "/repos/7/limits")[0]!.body).toEqual({ workflow: null, ram_mb: null, cpus: null });
    expect(toastItems().map((t) => t.message)).toContain("Limits cleared");
  });

  it("sets and clears workflow limits, and uses a suggestion", async () => {
    server((url, init) =>
      (init.method === "PUT" && url.endsWith("/repos/7/limits")) || (init.method === "POST" && url.endsWith("/limits/accept"))
        ? json(LIMITS)
        : undefined,
    );
    const { view } = await render("/repos/7/limits");
    await click(button(view, "Clear .github/workflows/ci.yml"));
    expect(sent("PUT", "/repos/7/limits")[0]!.body).toEqual({ workflow: ".github/workflows/ci.yml", ram_mb: null, cpus: null });
    const forms = view.querySelectorAll("form");
    const wf = forms[1]!;
    await type(byLabel(wf, "Workflow file"), ".github/workflows/build.yml");
    await type(byLabel(wf, "RAM (MB)"), "512");
    await click(button(view, "Save workflow limits"));
    expect(sent("PUT", "/repos/7/limits")[1]!.body).toEqual({ workflow: ".github/workflows/build.yml", ram_mb: 512, cpus: null });
    expect(byLabel(wf, "Workflow file").value).toBe("");
    await click(button(view, "Use 1300 MB"));
    expect(sent("POST", "/limits/accept")[0]!.body).toEqual({ workflow: ".github/workflows/ci.yml", ram_mb: 1300 });
    expect(toastItems().map((t) => t.message)).toContain("Saved 1300 MB RAM for .github/workflows/ci.yml");
  });

  it("shows Saving… only on the suggestion whose Use was pressed", async () => {
    const pr = { ...LIMITS.suggestions[0]!, event: "pull_request", suggested_ram_mb: 1400 };
    server((url, init) => {
      if (url.endsWith("/repos/7/limits") && (init.method ?? "GET") === "GET") return json({ ...LIMITS, suggestions: [...LIMITS.suggestions, pr] });
      if (init.method === "POST" && url.endsWith("/limits/accept")) return new Promise<Response>(() => {});
      return undefined;
    });
    const { view } = await render("/repos/7/limits");
    await click(button(view, "Use 1400 MB"));
    const labels = [...view.querySelectorAll('section[aria-label="Suggested RAM limits"] tbody button')].map((b) => b.textContent);
    expect(labels).toEqual(["Use 1300 MB", "Saving…"]);
  });

  it("says when the repository doesn't exist", async () => {
    const { view } = await render("/repos/8/limits");
    expect(view.textContent).toContain("This repository doesn't exist, or was removed.");
    const bad = await render("/repos/abc/limits");
    expect(bad.view.textContent).toContain("This repository doesn't exist");
    expect(calls.some((c) => c.url.includes("/repos/abc"))).toBe(false);
  });
});

// ---- Schedules page ----

describe("Schedules", () => {
  it("lists schedules with the next run in UTC, the last run and the explanation", async () => {
    const { view } = await render("/repos/7/schedules");
    expect(document.title).toBe("Schedules · api · Act-CI");
    expect(view.textContent).toContain("a nightly run of trunk");
    expect(view.textContent).toContain("Held: draining");
    expect(view.textContent).toContain("Runs must be at least 10 minutes apart.");
    expect(view.textContent).toContain("1 of 20");
    const row = view.querySelector('section[aria-label="Schedules"] tbody tr')!;
    expect(row.querySelector("time")!.textContent).toBe("2026-12-11 03:00 UTC");
    expect(row.querySelector("time")!.getAttribute("datetime")).toBe("2026-12-11T03:00:00.000000Z");
    expect(row.querySelector("a")!.getAttribute("href")).toBe("/runs/run_s1");
    expect(byLabel(view, "Ref").value).toBe("trunk"); // the add form starts on the default branch
  });

  it("adds, saves and removes schedules", async () => {
    server((url, init) => {
      if (init.method === "POST" && url.endsWith("/repos/7/schedules")) return json({ ...SCHEDULE, id: 4, cron: "@daily" });
      if (init.method === "PUT" && url.endsWith("/schedules/3")) return json({ ...SCHEDULE, cron: "0 4 * * *", updated_at: "u2" });
      if (init.method === "DELETE" && url.endsWith("/schedules/3")) return json(SCHEDULE);
      return undefined;
    });
    const { view } = await render("/repos/7/schedules");
    await type(byLabel(view, "Cron (UTC)"), "@daily");
    await type(byLabel(view, "Workflow file"), " ");
    await click(button(view, "Add schedule"));
    expect(sent("POST", "/repos/7/schedules")[0]!.body).toEqual({ cron: "@daily", ref: "trunk", workflow: null, event: null, enabled: true });
    expect(byLabel(view, "Cron (UTC)").value).toBe("");
    const cron = view.querySelector<HTMLInputElement>('input[aria-label="Cron expression for schedule #3"]')!;
    await type(cron, "0 4 * * *");
    await click(button(view, "Save schedule #3"));
    expect(sent("PUT", "/schedules/3")[0]!.body).toEqual({ cron: "0 4 * * *", ref: "main", workflow: null, event: null, enabled: true });
    expect(toastItems().map((t) => t.message)).toContain("Schedule saved");
    await click(button(view, "Remove schedule #3"));
    expect(sent("DELETE", "/schedules/3")).toHaveLength(1);
    expect(toastItems().map((t) => t.message)).toContain("Schedule removed");
  });

  it("keeps a row being edited while the list refreshes, and follows the server otherwise", async () => {
    let version = 1;
    server((url, init) =>
      (init.method ?? "GET") === "GET" && url.endsWith("/repos/7/schedules")
        ? json({ ...SCHEDULES, schedules: [{ ...SCHEDULE, ref: `r${version}`, updated_at: `u${version}` }] })
        : undefined,
    );
    const { view } = await render("/repos/7/schedules");
    const ref = () => view.querySelector<HTMLInputElement>('input[aria-label="Ref for schedule #3"]')!;
    expect(ref().value).toBe("r1");
    version = 2;
    await settle(31_000);
    expect(ref().value).toBe("r2"); // untouched: follows the server
    await type(ref(), "mine");
    version = 3;
    await settle(31_000);
    expect(ref().value).toBe("mine"); // typed: kept
  });

  it("shows the server's error for a bad cron, and keeps the text", async () => {
    server((url, init) =>
      init.method === "POST" && url.endsWith("/repos/7/schedules")
        ? json({ detail: "Schedule: runs must be at least 10 minutes apart", code: "invalid_request" }, 422)
        : undefined,
    );
    const { view } = await render("/repos/7/schedules");
    await type(byLabel(view, "Cron (UTC)"), "* * * * *");
    await click(button(view, "Add schedule"));
    expect(view.textContent).toContain("Schedule: runs must be at least 10 minutes apart");
    expect(byLabel(view, "Cron (UTC)").value).toBe("* * * * *");
  });
});


// ---- Focus after every action (a disabled or unmounted button would drop it on the page) ----

describe("focus after an action", () => {
  const active = () => document.activeElement as HTMLElement;
  const pending = () => {
    const box: { answer: (r: Response) => void } = { answer: () => {} };
    return { box, promise: () => new Promise<Response>((r) => (box.answer = r)) };
  };
  const hold = async (el: HTMLElement) => {
    el.focus();
    await act(async () => el.dispatchEvent(new KeyboardEvent("keydown", { key: " ", bubbles: true })));
    await settle(1300);
  };

  it("clearing the cache keeps the focus on its hold button, while clearing and after", async () => {
    const p = pending();
    server((url, init) => (init.method === "POST" && url.endsWith("/dependency-cache/clear") ? p.promise() : undefined));
    const { view } = await render("/repos");
    const btn = button(view, "Hold to clear cache");
    await hold(btn);
    expect(sent("POST", "/dependency-cache/clear")).toHaveLength(1);
    expect(active()).toBe(btn);
    expect(btn.textContent).toBe("Clearing…");
    expect(isOff(btn)).toBe(true);
    await act(async () => p.box.answer(json({ cleared_bytes: 4096 })));
    await settle();
    expect(active()).toBe(btn);
    expect(btn.textContent).toBe("Hold to clear cache");
    expect(isOff(btn)).toBe(false);
  });

  it("a hold button ignores holds while its action runs", async () => {
    const p = pending();
    server((url, init) => (init.method === "POST" && url.endsWith("/dependency-cache/clear") ? p.promise() : undefined));
    const { view } = await render("/repos");
    const btn = button(view, "Hold to clear cache");
    await hold(btn);
    await act(async () => btn.dispatchEvent(new KeyboardEvent("keyup", { key: " ", bubbles: true })));
    await hold(btn);
    expect(sent("POST", "/dependency-cache/clear")).toHaveLength(1);
  });

  it("a failed repository removal leaves the focus on its hold button", async () => {
    server((url, init) => (init.method === "DELETE" && url.endsWith("/repos/7") ? json({ detail: "Runs are active", code: "conflict" }, 409) : undefined));
    const { view } = await render("/repos");
    const btn = button(view, "Hold to remove api");
    await hold(btn);
    await settle();
    expect(sent("DELETE", "/repos/7")).toHaveLength(1);
    expect(toastItems().map((t) => t.message)).toContain("Couldn't remove api: Runs are active");
    expect(active()).toBe(btn);
  });

  it("a removed repository's row takes the focus to the table's heading", async () => {
    let removed = false;
    server((url, init) => {
      if (init.method === "DELETE" && url.endsWith("/repos/7")) {
        removed = true;
        return json({ id: 7, name: "api" });
      }
      if (removed && url.endsWith("/admin/api/repos")) return json(repos({ repos: repos().repos.slice(1) }));
      return undefined;
    });
    const { view } = await render("/repos");
    await hold(button(view, "Hold to remove api"));
    await settle();
    expect(active().tagName).toBe("H2");
    expect(active().textContent).toBe("Configured repositories");
  });

  it("Run HEAD keeps the focus while starting and after a failure", async () => {
    const p = pending();
    server((url, init) => (init.method === "POST" && url.endsWith("/repos/7/run") ? p.promise() : undefined));
    const { view } = await render("/repos");
    const btn = button(view, "Run HEAD of api");
    btn.focus();
    await click(btn);
    expect(btn.textContent).toBe("Starting…");
    expect(isOff(btn)).toBe(true);
    expect(isOff(button(view, "Run HEAD of web"))).toBe(true);
    await click(button(view, "Run HEAD of web")); // ignored while one starts
    expect(sent("POST", "/run")).toHaveLength(1);
    expect(active()).toBe(btn);
    await act(async () => p.box.answer(json({ detail: "Drain mode is on", code: "conflict" }, 409)));
    await settle();
    expect(active()).toBe(btn);
  });

  it("Save repository keeps the focus while saving and after a failure", async () => {
    const p = pending();
    server((url, init) => (init.method === "POST" && url.endsWith("/admin/api/repos") ? p.promise() : undefined));
    const { view } = await render("/repos");
    await type(byLabel(view, "Repository name"), "new");
    await type(byLabel(view, "Git clone URL"), "https://github.com/example/new.git");
    const btn = button(view, "Save repository");
    btn.focus();
    await click(btn);
    expect(isOff(btn)).toBe(true);
    expect(active()).toBe(btn);
    // Enter in a field doesn't send it again while it's saving.
    await act(async () => btn.closest("form")!.requestSubmit(btn));
    expect(sent("POST", "/admin/api/repos")).toHaveLength(1);
    await act(async () => p.box.answer(json({ detail: "That name is taken", code: "conflict" }, 409)));
    await settle();
    expect(active()).toBe(btn);
    expect(isOff(btn)).toBe(false);
  });

  it("Save Git connection keeps the focus while saving", async () => {
    const p = pending();
    server((url, init) => (init.method === "PUT" && url.endsWith("/git-credential") ? p.promise() : undefined));
    const { view } = await render("/repos");
    await type(byLabel<HTMLTextAreaElement>(view, "Token or private key"), TOKEN);
    const btn = button(view, "Save Git connection");
    btn.focus();
    await click(btn);
    expect(isOff(btn)).toBe(true);
    expect(active()).toBe(btn);
    await act(async () => p.box.answer(json({ configured: true, type: "token", updated_at: null })));
    await settle();
    expect(active()).toBe(btn);
  });

  it("a removed schedule takes the focus to the Schedules heading", async () => {
    let gone = false;
    server((url, init) => {
      if (init.method === "DELETE" && url.endsWith("/schedules/3")) {
        gone = true;
        return json(SCHEDULE);
      }
      if ((init.method ?? "GET") === "GET" && url.endsWith("/repos/7/schedules") && gone) return json({ ...SCHEDULES, schedules: [] });
      return undefined;
    });
    const { view } = await render("/repos/7/schedules");
    const btn = button(view, "Remove schedule #3");
    btn.focus();
    await click(btn);
    expect(sent("DELETE", "/schedules/3")).toHaveLength(1);
    expect(view.querySelector('section[aria-label="Schedules"] tbody')).toBeNull();
    expect(active().tagName).toBe("H2");
    expect(active().textContent).toBe("Schedules");
  });

  it("a failed schedule removal, or a save, keeps the focus on its button", async () => {
    const save = pending();
    server((url, init) => {
      if (init.method === "DELETE" && url.endsWith("/schedules/3")) return json({ detail: "Not Found", code: "not_found" }, 404);
      if (init.method === "PUT" && url.endsWith("/schedules/3")) return save.promise();
      return undefined;
    });
    const { view } = await render("/repos/7/schedules");
    const rm = button(view, "Remove schedule #3");
    rm.focus();
    await click(rm);
    expect(active()).toBe(rm);
    const sv = button(view, "Save schedule #3");
    sv.focus();
    await click(sv);
    expect(isOff(sv)).toBe(true);
    expect(active()).toBe(sv);
    await act(async () => save.box.answer(json({ ...SCHEDULE, updated_at: "u2" })));
    await settle();
    expect(active()).toBe(sv);
  });

  it("Add schedule keeps the focus while adding", async () => {
    const p = pending();
    server((url, init) => (init.method === "POST" && url.endsWith("/repos/7/schedules") ? p.promise() : undefined));
    const { view } = await render("/repos/7/schedules");
    await type(byLabel(view, "Cron (UTC)"), "@daily");
    const btn = button(view, "Add schedule");
    btn.focus();
    await click(btn);
    expect(isOff(btn)).toBe(true);
    expect(active()).toBe(btn);
  });

  it("a cleared workflow limit takes the focus to the Workflow limits heading", async () => {
    let cleared = false;
    const none = { ...LIMITS, limits: { ...LIMITS.limits, workflows: [] } };
    server((url, init) => {
      if (init.method === "PUT" && url.endsWith("/repos/7/limits")) {
        cleared = true;
        return json(none);
      }
      if ((init.method ?? "GET") === "GET" && url.endsWith("/repos/7/limits") && cleared) return json(none);
      return undefined;
    });
    const { view } = await render("/repos/7/limits");
    const btn = button(view, "Clear .github/workflows/ci.yml");
    btn.focus();
    await click(btn);
    expect(view.querySelector('section[aria-label="Workflow limits"] tbody')).toBeNull();
    expect(active().tagName).toBe("H2");
    expect(active().textContent).toBe("Workflow limits");
  });

  it("a used suggestion takes the focus to the Suggested RAM limits heading", async () => {
    let used = false;
    const set = { ...LIMITS, suggestions: [{ ...LIMITS.suggestions[0]!, current_ram_mb: 1300, same_as_current: true }, LIMITS.suggestions[1]!] };
    server((url, init) => {
      if (init.method === "POST" && url.endsWith("/limits/accept")) {
        used = true;
        return json(set);
      }
      if ((init.method ?? "GET") === "GET" && url.endsWith("/repos/7/limits") && used) return json(set);
      return undefined;
    });
    const { view } = await render("/repos/7/limits");
    const btn = button(view, "Use 1300 MB for .github/workflows/ci.yml, push");
    btn.focus();
    await click(btn);
    expect(view.textContent).toContain("Already set");
    expect(active().tagName).toBe("H2");
    expect(active().textContent).toBe("Suggested RAM limits");
  });

  it("Save repository defaults and Save workflow limits keep the focus while saving", async () => {
    const p = pending();
    server((url, init) => (init.method === "PUT" && url.endsWith("/repos/7/limits") ? p.promise() : undefined));
    const { view } = await render("/repos/7/limits");
    const btn = button(view, "Save repository defaults");
    btn.focus();
    await click(btn);
    expect(isOff(btn)).toBe(true);
    expect(active()).toBe(btn);
    const wf = button(view, "Save workflow limits");
    expect(isOff(wf)).toBe(false); // its own action
  });
});

describe("row actions name their row", () => {
  it("hold-to-remove names the repository, and Use names the workflow and event", async () => {
    const { view } = await render("/repos");
    const holds = [...view.querySelectorAll('section[aria-label="Configured repositories"] tbody button')]
      .filter((b) => b.textContent === "Hold to remove")
      .map((b) => b.getAttribute("aria-label"));
    expect(holds).toEqual(["Hold to remove api", "Hold to remove web"]);
    await act(async () => root!.unmount());
    root = null;
    const limits = await render("/repos/7/limits");
    const use = [...limits.view.querySelectorAll('section[aria-label="Suggested RAM limits"] tbody button')];
    expect(use.map((b) => [b.textContent, b.getAttribute("aria-label")])).toEqual([
      ["Use 1300 MB", "Use 1300 MB for .github/workflows/ci.yml, push"],
    ]);
  });

  it("names the repository default's suggestion so", async () => {
    server((url, init) =>
      (init.method ?? "GET") === "GET" && url.endsWith("/repos/7/limits")
        ? json({ ...LIMITS, suggestions: [{ ...LIMITS.suggestions[1]!, ready: true, suggested_ram_mb: 1200, runs_needed: 0 }] })
        : undefined,
    );
    const { view } = await render("/repos/7/limits");
    expect(button(view, "Use 1200 MB for all workflows (repository default), push")).toBeTruthy();
  });
});

describe("the repository form's checks (noValidate: problems show under their fields)", () => {
  const data = repos();
  const blank = initialRepoForm(data, null);
  const ok = { ...blank, name: "new-repo", git_url: "https://example.com/x.git" };

  it("passes a good form", () => {
    expect(repoFormProblems(ok, ok, null, data.defaults)).toEqual({});
  });

  it("names a missing, too long or badly formed repository name in plain words, never a regex", () => {
    expect(repoFormProblems({ ...ok, name: "  " }, ok, null, data.defaults).name).toBe("Enter a repository name.");
    const long = repoFormProblems({ ...ok, name: "a".repeat(130) }, ok, null, data.defaults).name!;
    expect(long).toBe("Repository names are at most 128 characters; this one has 130.");
    const bad = repoFormProblems({ ...ok, name: "-x y" }, ok, null, data.defaults).name!;
    expect(bad).toMatch(/letters, digits/);
    expect(bad).not.toMatch(/\^|\$|\[/);
    expect(repoFormProblems({ ...ok, name: "a".repeat(128) }, ok, null, data.defaults)).toEqual({});
  });

  it("checks the clone URL and the run timeout", () => {
    const found = repoFormProblems({ ...ok, git_url: "", timeout_seconds: "0" }, ok, null, data.defaults);
    expect(found.git_url).toBe("Enter the Git clone URL.");
    expect(found.timeout_seconds).toBe("Run timeout must be a whole number of seconds from 1 to 86400.");
    expect(repoFormProblems({ ...ok, git_url: "-x" }, ok, null, data.defaults).git_url).toMatch(/can't start with -/);
    expect(repoFormProblems({ ...ok, timeout_seconds: "" }, ok, null, data.defaults).timeout_seconds).toBe("Enter a run timeout in seconds.");
  });

  it("checks the numbers against the server's limits", () => {
    const found = repoFormProblems({ ...ok, reuse_hours: "500", max_active_runs: "0", queue_priority: "11" }, ok, null, data.defaults);
    expect(found.reuse_hours).toBe("Reuse hours must be a whole number from 0 to 168.");
    expect(found.max_active_runs).toBe("Max active runs must be a whole number from 1 to 1000, or blank for no limit.");
    expect(found.queue_priority).toBe("Priority must be a whole number from -10 to 10.");
  });

  it("an edit checks the name and URL only when they were changed (an older name stays editable)", () => {
    const base = { ...initialRepoForm(data, REPO), name: "old name" };
    expect(repoFormProblems(base, base, REPO, data.defaults)).toEqual({});
    expect(repoFormProblems({ ...base, name: "" }, base, REPO, data.defaults).name).toBe("Enter a repository name.");
  });

  it("a credential only with a per-repo token or deploy key", () => {
    const found = repoFormProblems({ ...ok, credential_type: "global", credential_value: "x" }, ok, null, data.defaults);
    expect(found.credential_value).toMatch(/per-repo token or deploy key/);
  });
});

describe("the server's answers about a repository's fields", () => {
  // Act-CI's own checks answer 422 with only a message (ValidationApiError); FastAPI's, with fields.
  const err = (status: number, detail: string, fields?: unknown) => new ApiError(status, detail, "invalid_request", fields);

  it("go under the field they're about, in plain words", () => {
    expect(repoServerProblem(err(422, "Repo name must match ^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$"))).toEqual({
      field: "name",
      problem: expect.not.stringMatching(/\^|\$/),
    });
    expect(repoServerProblem(err(422, "Repository 'api' already exists"))).toEqual({ field: "name", problem: "Repository 'api' already exists" });
    expect(repoServerProblem(err(422, "git_url must be an https://, ssh://, or git@ repository URL"))?.field).toBe("git_url");
    expect(repoServerProblem(err(422, "timeout_seconds must be between 1 and 86400"))?.field).toBe("timeout_seconds");
    expect(repoServerProblem(err(422, "Priority must be between -10 and 10"))?.field).toBe("queue_priority");
    expect(repoServerProblem(err(422, "Allowed private networks: bad"))?.field).toBe("job_allowed_networks");
  });

  it("a 422's fields: 'Invalid request' alone never shows", () => {
    const tooLong = err(422, "Invalid request", [{ loc: ["body", "name"], msg: "String should have at most 128 characters", type: "string_too_long" }]);
    expect(repoServerProblem(tooLong)).toEqual({ field: "name", problem: "Repository names are at most 128 characters." });
    const url = err(422, "Invalid request", [{ loc: ["body", "git_url"], msg: "String should have at most 2048 characters", type: "string_too_long" }]);
    expect(repoServerProblem(url)).toEqual({ field: "git_url", problem: "The Git clone URL is at most 2048 characters." });
  });

  it("anything else stays with the form's own message", () => {
    expect(repoServerProblem(err(500, "boom"))).toBeNull();
    expect(repoServerProblem(new Error("x"))).toBeNull();
  });
});
