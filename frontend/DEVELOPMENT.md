# Developing the web app

The admin UI is this React app (ACT-13; the Jinja pages were removed in ACT-50). The server sends
its `index.html` at every page URL and the app gets its data from `/admin/api`. Only the login page
(`templates/login.html`) is still made by the server.

## Stack

Vite 8, React 19, TypeScript 5, React Router 8 in data mode (`createBrowserRouter`, a
`route.lazy` per page) and TanStack Query 5. Vitest for unit tests, Python Playwright for browser
tests. Versions are pinned exactly in `package.json` and `package-lock.json`. Add a library only
when a change needs it, and never one that injects `<style>` tags (the CSP forbids them).

`.npmrc` turns off dependencies' install scripts and pins exact versions on `npm install`.

## Layout

```text
index.html          the page, with the inline theme script (the only inline script allowed)
vite.config.ts      build (base /ui-assets/app/, first-load chunks) and dev-server proxy
scripts/            postbuild.mjs (gzip copies, build manifest), check-size.mjs, tests
src/main.tsx        router, QueryClient, LinkProvider; imports Omakase's CSS and app.css
src/app.css         the shell's styles (sidebar, phone bar and menu, messages); no inline styles
src/routePaths.ts   the route tree as plain data (ids, paths, nesting), with no imports
src/routes.tsx      builds the router from it: each route's component or lazy page module
src/pages/          one module per page, exporting `Component`
src/components/     app parts: the shell (AppShell, Sidebar, MobileNav, SearchPalette, Toaster),
                    error pages (RouteError, PageError, BlockedPage) and loading placeholders
src/lib/            API client, data hooks, links, prefetch, build ID, nav, theme, toasts
src/api/            openapi.json and types.ts, generated from the server (don't edit)
```

Rules the unit tests enforce (`src/structure.test.ts`):

- Every page is lazy. Nothing outside `pages/` imports a page module statically.
- `routePaths.ts` imports nothing. The build reads it with Node alone (no app code runs), so
  app modules may use `window`, `document` or Vite aliases at module level. Add a page there
  (its path) and in `routes.tsx` (its module); the type check requires both.
- Pages and components get data through hooks in `lib/data.ts`, never `fetch` or `lib/api.ts`
  directly, and never use `dangerouslySetInnerHTML`.
- Links use `<AppLink href>`. `main.tsx` provides React Router's `Link` through `LinkProvider`
  (which also feeds Omakase's `NavItem`, `Breadcrumb` and `StatusTabs`); links to URLs the app
  doesn't own become normal links, so the server page loads.
- Every page sets its title with `usePageTitle` (rule 5).

## The shell

`components/AppShell.tsx` is the layout around every page. Everything in it comes from
`lib/nav.ts` (`NAV`):

- **Sidebar** (`Sidebar.tsx`): Runs, Needs you (a red count only for unresolved failures),
  Repositories, Impact, the repos (their runs), then API tokens, GitHub, Activity log (a red count
  of blocked requests) and Backup; the theme (Light, Dark, Auto) and Sign out (only when password
  login is on: a real form POST to `/logout` with the CSRF token). Counts come from
  `/admin/api/shell`, every 30 s and after every action (`queryClient.ts`). Links go through the
  router, with code and data preloaded on hover and focus; links to URLs the app doesn't own
  (login, downloads) are plain links.
- **Phone** (under 860 px, `MobileNav.tsx`): a bottom bar with Runs, Needs you, Repos, Search and
  Menu. Menu opens the whole sidebar as a sheet, so nothing is cut off at 390 px.
- **Theme** (`lib/theme.ts`): `om-theme` in localStorage, `data-theme` on `<html>`, set before the
  first paint by `index.html`'s script; other tabs follow.
- **Search** (`SearchPalette.tsx`, Omakase's `CommandPalette`): `/` (not while typing or in a
  dialog) and Cmd/Ctrl+K open it, Esc closes, Enter goes. Pages, repos and themes.
- **Messages** (`lib/toasts.ts`): `toast.success(text)`, `toast.error(text)`, or
  `toast.pending(text)` then `.success(...)`/`.error(...)` on what it returns; an optional
  `action` (`{ label, href }` or `{ label, onClick }`). Text only. Errors, and messages with an
  action, stay until dismissed; others go after 5 s. Dismissing one moves focus to the next.
- **Errors and loading**: a page's error shows inside the shell (the `pages` layout route);
  `PageError` (with Try again) and `RefreshNote` for a page's own data; `PageLoading` for content
  still loading (render the page's `<h1>` first); a thin bar while a navigation takes over 150 ms.
- **Focus** (rule 5): on a page change, focus moves to the page's `<h1>` (or `<main>` until it
  appears), never on background refreshes or a change of filters. A "Skip to content" link
  comes first.

## Tables

Every data table uses `TableBox` (`src/components/TableBox.tsx`, styles in
`src/pages/table.css`), so tables behave the same everywhere:

- One column (`act-c-fill`, usually the name) takes the room left and cuts its text with an
  ellipsis (`act-clip`, the whole text in a `title`). Other columns are as wide as their content.
- The row actions (`act-c-act`) are the last column, always whole. No sticky columns: they hid the
  columns under them.
- Under 940 px of box, columns marked `act-c-opt` go, and what they held shows in the row
  instead, in an `act-alt` line (usually under the name): data never just vanishes. Under 640 px
  (phones), each row is a card of "label value" lines, the labels from each cell's `data-label`
  (drawn, not read: the hidden headings still name each cell), and values wrap instead of being
  cut.
- Any cell holding user or API text (names, refs, groups, images) must cut it (`act-clip` with a
  `title`) or let it wrap: long unbroken strings must never widen a table.
- The box scrolls sideways only if a table still can't fit, and never at 1024 px and up. Only
  then can it take the focus (so keyboard users can scroll it).

`tests/browser/test_tables.py` checks every table at 360 to 1920 px, light and dark, and sweeps
the widths for any sideways scrolling.

## Commands

```bash
npm ci              # install exactly what package-lock.json lists
npm run typecheck   # tsconfig.json (the app, browser types only) and tsconfig.node.json
                    # (vite.config.ts, scripts/ and the tests, with Node's types)
npm test            # Vitest
npm run build       # dist/: Vite build, then scripts/postbuild.mjs
npm run size        # fails above the size limits
npm run api-types   # src/api/types.ts from src/api/openapi.json (add -- --check to only check)
npm run dev         # dev server, see below
```

## The admin API and its types

The app gets all its data from `/admin/api` (`src/act_ci/admin_api.py`). Every route declares a
`response_model` (`admin_api_models.py`); a Python test fails when one doesn't. After changing a
route or a model, regenerate the types and commit both files:

```bash
python scripts/admin_api_types.py   # from the repo root: writes src/api/openapi.json, then runs
                                    # `npm run api-types` here if node_modules exists
```

`src/api/types.ts` is made by `openapi-typescript` (pinned exactly), with the schema's SHA-256 on
its first line. Level 1 (`tests/test_admin_api_types.py`) fails when `openapi.json` doesn't match
the routes or `types.ts` wasn't made from it, without Node; Vitest and CI (`npm run api-types --
--check`) compare the whole file. Use the types through `lib/api.ts` (`ApiSchema<"AdminShell">`,
`ApiOk<"/admin/api/shell">`) and `getQuery("/admin/api/runs/{run_id}", { run_id })` in
`lib/data.ts`.

How the client talks to it (`lib/api.ts`, `lib/auth.ts`):

- Errors are `{"detail", "code"}` (plus `fields` for `422`, never with the submitted values) and
  become `ApiError` with `status` and `code`.
- Actions (POST, PUT, DELETE) send `X-CSRF-Token`. The token comes from `GET /admin/api/session`
  and stays in memory, never in the query cache. `/session` keeps a valid CSRF cookie, so tabs
  never invalidate each other. On `403 csrf_invalid` (expired token or cookie) the client gets a
  new token and sends the action once more: the server refused it before doing anything. Actions
  failing together share one `/session` request. Nothing else is ever retried, and
  `403 origin_rejected` (another site sent it) never is.
- `401 login_required` never throws away what's on screen. Queries that show data pause (they
  wait without sending anything) and keep it, and `AppShell` shows a banner whose "Sign in again"
  link opens `/login?next=<this page>` in a new tab. An action fails with that error, and
  `<ActionError>` shows the same link, so the form keeps what was typed. The tab asks
  `/session` again when it's shown or focused, or the link is used (once, never on a timer);
  when that works, every query refreshes. A query with nothing to show yet (a page's first
  load) gets the full-page "Sign in again" instead, with a "Try again" button.
- `403 access_refused` shows the refusal message instead of any page and clears the query
  cache; it checks again the same way.
- The query cache is cleared only on sign-out and refusal: Act-CI has one admin, so whoever
  signs in again may see what the tab already showed.
- Request validators on `/admin/api` must never put a submitted value in an error message: the
  API replaces `ValueError` and `AssertionError` messages with a fixed one, unless the validator
  raises `SafeValueError`. Request bodies are capped at 1 MiB (`413 too_large`).
- Signing out stays a form POST to `/logout`; `useSignOut()` in `lib/signOut.ts` gives the form
  its token. On submit the app stops sending anything to `/admin/api` and shows no signed-out
  banner or page (a racing 401 changes nothing); the cache and token are cleared on `pagehide`,
  and a page restored from the back/forward cache reloads.
- Every response's `X-Act-CI-Build` (errors too) is noted for `lib/buildWatch.ts`.

Data hooks (`lib/data.ts`): `useSession()` (password login on or off, version, build) and
`useShell()` (the sidebar's repos and counts). Wrap a
query in `polling(query, everyMs)` to refresh it: polling pauses in hidden tabs, refreshes when
the tab is visible again, doubles its wait after each error up to 30 s, and keeps the cached data
when a refresh fails (show `refreshError(result)` as a note). Preload a page's code and data on
hover or focus with its route's `handle.prefetch` (`lib/prefetch.ts`; never logs).

A page area's hooks go in their own module, for example `lib/repos.ts` (Repositories, Limits and
Schedules, ACT-48) and `lib/admin.ts` (API tokens, Activity, Backup, GitHub and Impact, ACT-49).

Every action (POST, PUT, DELETE) uses `useAction` (`lib/action.ts`), never TanStack's
`useMutation`: a mutation keeps its variables and result in the mutation cache for minutes after
the page goes (and for as long as the page watches it, whatever `gcTime` says), and many actions
carry a credential or secret. `useAction(send, onDone?, refresh?)` keeps them in the component
only. It gives `run(variables, { onSuccess, onError, onStart, onSettled }?)` (resolves to the answer, or `undefined`
if it failed or another run is in progress), `pending`, `running` (the variables of the run in
progress, to label its row's button), `error` (for `<ActionError>`) and `reset`. `onDone` puts the
server's answer in the cache before `run` resolves, so nothing shows as done before the server
confirms it; afterwards, whatever the outcome, it refreshes the sidebar and the `refresh` queries.
The per-call `onSuccess` and `onError` run only while the component is on the page; `onStart`
(called only when the request is really sent) and `onSettled` (always, even after the page has
gone) are for what outlives it, such as a pending toast that must not stay pending
(`toastHandlers` in `pages/runs/actionMessage.ts`). No page uses `useMutation`, and
`structure.test.ts` keeps it that way. `lib/action.test.tsx` checks that nothing it's given stays in
any cache or browser storage.

A form clears its secret fields after a save and keeps them (in React state only) when it fails. A
page that shows a secret clears it on `pagehide` (`flushSync`), so Back can't bring it back from the
back/forward cache after a full page load. A form that's shown next to polled data keeps what's
typed: it follows the server's changes only in fields that are unchanged, and an edit sends only the
fields that were changed, so a change made elsewhere meanwhile isn't undone.

## Build output

`npm run build` writes `dist/`:

- `index.html`, with `<meta name="act-ci-build">` added.
- `assets/<name>-<hash>.js|css` and a `.gz` copy of each (Node's zlib, level 9).
- `build-manifest.json`: the build ID, the theme script's SHA-256, the app's page URLs (from
  `src/routePaths.ts`, the tree the router is built from, so they can't drift: every route with a
  path, layouts included, as React Router matches them), the entry, the first-load and lazy chunks,
  each page's chunks, what `index.html` preloads for each page (`preload`, `param_patterns`; see
  "First load" below), and every file's size.

The Docker image builds this in a Node stage and copies `dist/` to `src/act_ci/static/app/` before
`pip install .`. From source, do the same by hand (from `frontend/`):

```bash
npm ci && npm run build
rm -rf ../src/act_ci/static/app && cp -r dist ../src/act_ci/static/app
pip install ..
```

`src/act_ci/spa.py` serves it:

- `index.html` only at the URL patterns in `SPA_PAGE_PATTERNS` (every admin page), after the
  admin access check (signed out: a redirect to `/login?next=`; bearer tokens are refused), with `Cache-Control: no-cache`, an ETag and this CSP:
  `default-src 'self'; script-src 'self' 'sha256-<theme script>'; style-src 'self'; object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'`.
  Patterns that could match `/api`, `/mcp`, `/admin/api`, `/ui-assets`, login, logout or the
  backup download are refused, and so is any pattern that would take GET requests from another
  route (an artifact download, a POST-only action...), checked against the app's real routes when
  the app starts.
- `SPA_PAGE_PATTERNS` must list exactly the app's routes (the manifest's `routes`; parameter names
  may differ), or the build counts as damaged. Add a page to both.
- A browser (`GET`, `Accept: text/html`) asking for an unknown URL outside `/api`, `/mcp`,
  `/admin/api`, `/ui-assets`, login, logout and the backup download gets `index.html` with a `404`
  status, after the same access check, and the app shows "Page not found" in the shell. Other
  clients and reserved URLs get the usual JSON `404`.
- `/ui-assets/app/assets/*` with `public, max-age=31536000, immutable`, the `.gz` copy when the
  browser accepts gzip (`Content-Encoding: gzip`, `Vary: Accept-Encoding`), and `404` for anything
  else under `/ui-assets/app/`. Hashed files are kept in memory once read (4 MiB at most, checked
  against the file's stat on each request).
- Without a build, page URLs return `503` ("isn't built"). A damaged build gets its own `503`
  ("files are damaged") and an error in the log at startup: the manifest's script hash must match
  `index.html`, `index.html` must load the manifest's entry, every file the manifest lists must
  exist, and its routes must match the server's page URLs. The API, MCP, `/healthz` and the login
  page don't need the build. The Docker image checks its build when it's built
  (`check_packaged_build`), and the Level 3 smoke test checks it again in the running container.
- `act_ci.spa.build_id(app)` gives the build ID, for the `X-Act-CI-Build` header on `/admin/api`.
  The app compares it with its own and, after an upgrade, loads the next page in full, however
  the navigation starts (a link, Back or Forward, or `router.navigate`; see `lib/buildWatch.ts`).
  It uses React Router's blocker, so the old code never commits the navigation. A router has one
  active blocker: a page's own `useBlocker` (an unsaved-changes prompt) replaces it while mounted.
  A missing code file reloads the page once per build per tab, then shows an error.
- When a login proxy (such as Umbrel's) redirects an `/admin/api` request, the app reloads the
  page so the proxy can show its login, at most once every 30 seconds per tab (never without
  `sessionStorage`). Otherwise it shows a full-page "Sign in again" error. That's for reading
  data only: an action (POST, PUT, DELETE) never reloads or replaces the page, so nothing typed is
  lost. Its form shows the error with `<ActionError error={mutation.error} />`, whose "Sign in
  again" link the user opens when ready. Every form uses `ActionError`.

The theme script in `index.html` is a copy of the one in `templates/login.html` (the `om-theme`
setting). Change both together. The CSP hash is computed from the built file, never by hand.

## First load

A first load with an empty cache must be no slower than the Jinja page it replaces (the plan's
quality gate, measured with `scripts/ui_bench`). Nothing may wait for something it could have
asked for earlier:

- Each page in `src/routePaths.ts` names its module (`page`) and the `/admin/api` reads it makes
  straight away (`data`); the root route's `data` are the shell's (`/session`, `/shell`). A `:name`
  in a read is the route's parameter, preloaded only when the value matches `PARAM_PATTERNS`.
  `src/firstLoad.test.ts` checks `data` against what each route's `handle.prefetch` really asks
  for, so a change to a page's queries that forgets `data` fails there.
- The build turns that into the manifest's `preload` map, and `spa.py` adds, at the end of
  `<head>`: `modulepreload` and stylesheet links for the page's chunks, and
  `<link rel="preload" as="fetch" crossorigin>` for its reads (the page's own only for an address
  without a query string, whose reads depend on it). Hints only: no data goes into `index.html`.
  Chromium's `fetch` reuses them because the app asks for the same URL with the same mode and
  credentials. An unused preload is a console warning (and fails the browser tests), so list only
  reads the page always makes.
- The fetch preloads go to Chromium-based browsers only (`spa.reuses_fetch_preloads`, from the
  `User-Agent`). Firefox reuses a fetch preload only for the default cache mode and
  `redirect: "follow"` (the app needs `no-store` and `manual`), and WebKit never reuses one, so
  there every read would reach the server twice.
- Firefox and WebKit get the same reads in the `data-act-ci-reads` attribute of a small script,
  `src/early.ts` (built as its own entry: one file, no imports, wrapped in a function; see
  `vite.config.ts`). It's a classic parser-blocking script placed before the first stylesheet,
  because both engines run async and module scripts only around the end of parsing, after the
  app's code. It starts each read with the app's exact request (`src/early.test.ts` checks), and
  `lib/api.ts` takes the response for the first request to that URL instead of sending its own
  (`lib/earlyReads.ts`), with the `auth.ts` ticket it reserved as the app's code loaded (the
  reads went out before any of the app's own). Once the first load's work has settled, or after
  10 s, what's left is dropped, so no later request gets an old answer. `index.html` varies on `User-Agent`, and its ETag says which
  variant it is.
- Reads that depend on the data come from a server-side provider
  (`app.state.spa.add_preload_provider(route, provider)`). Run details has one
  (`admin_api.run_page_preloads`): for a run that has ended, its report, its actions and its open
  steps' logs, built the same way as `lib/runs.ts` (`openSteps`, `fetchLogs`). Change both
  together; `tests/test_run_page_preloads.py` and the browser test
  `test_first_loads_use_every_preload_and_read_each_thing_once` check they agree.
- `main.tsx` doesn't render until the page's code and data, the session and the sidebar are in
  (`lib/boot.ts`), or 300 ms have passed, so the page appears whole in one render. A route's
  `handle.firstLoad` adds what the page asks for once its data is in (Run details: report, actions,
  logs). That render is synchronous (`flushSync`), so its effects run before the first paint; the
  tab title and the keyboard shortcuts use layout effects, so they're in place whenever a page
  shows, later renders included.

## Size limits

From the plan's quality gates, checked by `npm run size` in CI:

- First load (the entry, its static imports and their CSS, Omakase's included): 150 KB gzipped
  at most. The plan's gate counts only JavaScript; counting CSS too is stricter. `index.html`
  links Omakase's stylesheet from the server (`/ui-assets/omakase/css/omakase.css?v=<version>`,
  the one copy the login page uses too), and the check counts it gzipped. At that
  version the server sends it gzipped and cached for a year, with its fonts
  (`src/act_ci/omakase_assets.py`). Only `app.css` is bundled. The browser tests also measure
  what a first visit downloads.
- Each page, on top of the first load: its own chunk, everything it imports statically and their
  CSS, 50 KB gzipped at most. A chunk shared by two pages counts for both.
- Each lazily loaded chunk on its own: 50 KB gzipped at most.

The first load's code is three chunks of similar size: `react` (React and React DOM), `libs` (React
Router, TanStack Query and any other library) and the entry (the shell and what pages share). The
browser compiles each on its own thread as it arrives, which measured faster than one big chunk or a
separate small vendor chunk (ACT-51). Don't raise a limit without asking.

## Dev server

Two processes: Act-CI with demo data, and Vite.

```bash
# Terminal 1, from the repository root. Starts Act-CI in-process on 127.0.0.1:8755, with the
# worker off and Docker pointing nowhere, and temporary data.
python scripts/dev_server.py                  # no password: this computer only
python scripts/dev_server.py --password dev   # with the admin login

# Terminal 2
cd frontend && npm run dev                    # http://localhost:5173
```

Open `http://localhost:5173/`. Vite serves the app at every page URL and proxies these to Act-CI
(`ACT_CI_DEV_BACKEND`, default `http://127.0.0.1:8755`): `/admin/api`, `/api`, `/mcp`, `/healthz`,
`/login`, `/logout`, `/ui-assets` (except the app's own files), artifact downloads
(`/runs/<id>/artifacts/...`) and `/backup/download`.

No check is turned off. The proxy keeps the browser's `Host` header (`changeOrigin: false`), so
the origin and CSRF checks see the same host as the browser's `Origin`, and it sends no
`X-Forwarded-*`, `Forwarded` or `Via` headers (and removes any), so the connection still counts as
"this computer" for the no-password access check. With `--password`, log in at
`http://localhost:5173/login`.

The dev server applies no CSP; check CSP problems with a build and the browser tests.

To try a build through Act-CI itself:

```bash
npm run build
python scripts/dev_server.py --ui-dist frontend/dist   # from the repository root
# then open http://127.0.0.1:8755/
```

## Browser tests

`tests/browser/` starts Act-CI in-process on 127.0.0.1, serving the build in `frontend/dist`
(or `src/act_ci/static/app`, or `ACT_CI_UI_DIST`), and drives Chromium with Python Playwright.
They're marked `browser` and skipped unless you run `pytest -m browser`, and also when the build
or Playwright is missing (`ACT_CI_REQUIRE_BROWSER_TESTS=1` makes that an error, as in CI).

```bash
pip install -e ".[dev,browser]" && python -m playwright install chromium
pytest -m browser -v
```

The smoke test serves test page URLs (from a copy of the build whose manifest lists them as
routes; the app shows them as "not found") and checks: no console errors, nothing blocked by the
CSP, the theme set before the body exists, a lazy page loaded on hover and click without a full
reload, Back and refresh, and cache and gzip headers on hashed files.

The shell tests (`test_shell.py`) check the sidebar, themes (no flash, across tabs), search,
the phone bar and menu at 390 px (nothing cut off, no sideways scroll), focus and titles on
navigation, Sign out with password login, the first load's size, and run axe-core (the exact
version in `package.json`, read from `frontend/node_modules`, so run `npm ci` first) on each
screen: no serious or critical violations, light and dark. Set `ACT_CI_SCREENSHOTS_DIR` to save
screenshots of each screen.

## CI

`.github/workflows/frontend.yml` (`on: workflow_call`) runs `npm ci`, the type check, the API types
check, Vitest, the build and the size check, then the browser tests with the build. `tests.yml` calls it for pull
requests and `main`; `ci-publish.yml` calls it for tags, and publishing waits for it.
Dependabot (`.github/dependabot.yml`) proposes pip, npm, Docker base image and GitHub Actions updates weekly.
