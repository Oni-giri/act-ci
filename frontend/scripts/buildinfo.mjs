// Shared by postbuild.mjs and check-size.mjs, and tested by buildinfo.test.mjs.
import { createHash } from "node:crypto";

export const MANIFEST_NAME = "build-manifest.json";
export const BUILD_META = "act-ci-build";
export const COMPRESSIBLE = /\.(js|css)$/;

/**
 * One chunk in Vite's manifest (dist/.vite/manifest.json).
 * @typedef {{ file: string, isEntry?: boolean, isDynamicEntry?: boolean, imports?: string[], dynamicImports?: string[], css?: string[] }} ViteChunk
 * @typedef {Record<string, ViteChunk>} ViteManifest
 */

/**
 * Every inline <script> (no src attribute) in an HTML document, as its exact text.
 * @param {string} html
 * @returns {string[]}
 */
export function inlineScripts(html) {
  /** @type {string[]} */
  const scripts = [];
  const pattern = /<script\b([^>]*)>([\s\S]*?)<\/script\s*>/gi;
  for (const match of html.matchAll(pattern)) {
    if (!/\bsrc\s*=/i.test(match[1] ?? "")) scripts.push(match[2] ?? "");
  }
  return scripts;
}

/**
 * The stylesheets index.html links from the server's own static files (omakase.css), not the
 * app's hashed CSS under /ui-assets/app/, as the href written in the page.
 * @param {string} html
 * @returns {string[]}
 */
export function externalStylesheets(html) {
  /** @type {string[]} */
  const hrefs = [];
  for (const match of html.matchAll(/<link\b([^>]*)>/gi)) {
    const attrs = match[1] ?? "";
    if (!/\brel\s*=\s*["']?stylesheet\b/i.test(attrs)) continue;
    const href = /\bhref\s*=\s*["']([^"']*)["']/i.exec(attrs)?.[1] ?? "";
    if (!href.startsWith("/ui-assets/app/")) hrefs.push(href);
  }
  return hrefs;
}

/**
 * The CSP source hash of a script: base64 SHA-256 of its UTF-8 text.
 * @param {string} text
 */
export function scriptHash(text) {
  return createHash("sha256").update(text, "utf8").digest("base64");
}

/**
 * A build ID that changes whenever any served file changes.
 * @param {Iterable<[string, Uint8Array]>} files name and content of each file
 */
export function computeBuildId(files) {
  const hash = createHash("sha256");
  for (const [name, content] of [...files].sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0))) {
    hash.update(name).update("\0").update(createHash("sha256").update(content).digest()).update("\0");
  }
  return hash.digest("hex").slice(0, 20);
}

/**
 * Adds <meta name="act-ci-build"> after <meta charset>, so the app knows which build it is.
 * @param {string} html
 * @param {string} buildId
 */
export function addBuildMeta(html, buildId) {
  if (!/^[0-9a-f]+$/.test(buildId)) throw new Error(`Bad build ID: ${buildId}`);
  const tag = `<meta name="${BUILD_META}" content="${buildId}">`;
  const charset = /<meta charset="utf-8">/i;
  if (!charset.test(html)) throw new Error('index.html needs <meta charset="utf-8">');
  return html.replace(charset, (m) => `${m}\n  ${tag}`);
}

/** The app's entry and the first-load reads script's, as keys of Vite's manifest. */
export const INDEX_ENTRY = "index.html";
export const EARLY_ENTRY = "src/early.ts";

/**
 * What a first visit downloads (the entry and everything it imports statically, and their CSS),
 * the lazily loaded chunks, and for each lazily loaded page what opening it downloads on top of
 * the first load: its own chunk and everything that imports statically, with their CSS.
 * @param {ViteManifest} viteManifest
 */
export function chunkGraph(viteManifest) {
  const entries = Object.entries(viteManifest);
  const entryKey = viteManifest[INDEX_ENTRY]?.isEntry ? INDEX_ENTRY : undefined;
  if (!entryKey) throw new Error("Vite's manifest has no index.html entry");
  const first = staticClosure(viteManifest, entryKey, { js: new Set(), css: new Set() });
  // The first-load reads script (src/early.ts): part of the first load in Firefox and WebKit.
  const early = viteManifest[EARLY_ENTRY];
  if (!early?.isEntry) throw new Error(`Vite's manifest has no ${EARLY_ENTRY} entry`);
  if (early.imports?.length || early.dynamicImports?.length || early.css?.length) {
    throw new Error(`${EARLY_ENTRY} must be one file: it imports ${[...(early.imports ?? []), ...(early.dynamicImports ?? []), ...(early.css ?? [])].join(", ")}`);
  }
  first.js.add(early.file);
  /** @type {Set<string>} */
  const css = new Set();
  for (const [, chunk] of entries) for (const file of chunk.css ?? []) css.add(file);
  const lazy = entries
    .map(([, chunk]) => chunk.file)
    .filter((file) => file.endsWith(".js") && !first.js.has(file));
  /** @type {Record<string, { js: string[], css: string[] }>} */
  const pages = {};
  for (const [key, chunk] of entries.sort(([a], [b]) => (a < b ? -1 : 1))) {
    if (!chunk.isDynamicEntry) continue;
    const page = staticClosure(viteManifest, key, first);
    pages[key] = { js: [...page.js].sort(), css: [...page.css].sort() };
  }
  return {
    entry: /** @type {ViteChunk} */ (viteManifest[entryKey]).file,
    early: early.file,
    firstLoadJs: [...first.js].sort(),
    firstLoadCss: [...first.css].sort(),
    lazyJs: [...new Set(lazy)].sort(),
    css: [...css].sort(),
    pages,
  };
}

/**
 * The JS and CSS files a chunk loads (itself and its static imports, recursively), leaving out
 * the ones in `loaded`.
 * @param {ViteManifest} viteManifest
 * @param {string} key
 * @param {{ js: Set<string>, css: Set<string> }} loaded
 */
function staticClosure(viteManifest, key, loaded) {
  /** @type {{ js: Set<string>, css: Set<string> }} */
  const out = { js: new Set(), css: new Set() };
  /** @type {Set<string>} */
  const seen = new Set();
  /** @param {string} k */
  const visit = (k) => {
    const chunk = viteManifest[k];
    if (!chunk || seen.has(k)) return;
    seen.add(k);
    if (!loaded.js.has(chunk.file)) out.js.add(chunk.file);
    for (const file of chunk.css ?? []) if (!loaded.css.has(file)) out.css.add(file);
    for (const imported of chunk.imports ?? []) visit(imported);
  };
  visit(key);
  return out;
}

/**
 * A React Router route, as far as pagePaths needs it.
 * @typedef {{ readonly path?: string, readonly index?: boolean, readonly children?: readonly RouteLike[] }} RouteLike
 */

/**
 * The URL paths of the app's pages, from its route tree, for the build manifest. The server
 * checks them against its own page list (SPA_PAGE_PATTERNS in src/act_ci/spa.py).
 *
 * The same URLs React Router matches: every route with a path, including layouts with children
 * (React Router matches "/runs" for a "runs" layout even when only ":runId" is below it); index
 * routes at their parent's path; pathless layouts only through their children; and not the
 * catch-all "*" (the "not found" page). Paths use plain text and ":name" parts only, which the
 * server can serve.
 * @param {readonly RouteLike[]} routes
 * @param {string} [parent]
 * @returns {string[]}
 */
export function pagePaths(routes, parent = "/") {
  /** @type {Set<string>} */
  const paths = new Set();
  for (const route of routes) {
    if (route.path === "*") continue;
    const path = route.index || route.path === undefined ? parent : joinPath(parent, route.path);
    if (route.index || route.path !== undefined) paths.add(checkServable(path));
    if (route.children?.length) for (const child of pagePaths(route.children, path)) paths.add(child);
  }
  return [...paths].sort();
}

/** @param {string} path */
function checkServable(path) {
  for (const part of path === "/" ? [] : path.split("/").slice(1)) {
    if (!/^(?:[A-Za-z0-9._~-]+|:[A-Za-z_][A-Za-z0-9_]*)$/.test(part)) {
      throw new Error(`The server can't serve the route ${JSON.stringify(path)}: use plain text and :name parts`);
    }
  }
  return path;
}

/**
 * A route with what the first load needs (routePaths.ts): its page module and /admin/api reads.
 * @typedef {{ readonly path?: string, readonly index?: boolean, readonly page?: string, readonly data?: readonly string[], readonly children?: readonly PreloadRoute[] }} PreloadRoute
 */

/**
 * @typedef {{ js: string[], css: string[], data: string[], layout_data: string[] }} PagePreload
 */

// An /admin/api read the server may preload: a path after /admin/api, with plain text and ":name"
// parts, and an optional fixed query string.
const DATA_PATH = /^\/(?:[A-Za-z0-9._~-]+|:[A-Za-z_][A-Za-z0-9_]*)(?:\/(?:[A-Za-z0-9._~-]+|:[A-Za-z_][A-Za-z0-9_]*))*(?:\?[A-Za-z0-9._~=&-]+)?$/;

/**
 * For each page URL (the same as pagePaths), what the server asks the browser to preload in
 * index.html (src/act_ci/spa.py): the page module's files (from chunkGraph's `pages`, keyed by
 * Vite's "src/<module>.tsx"), its own /admin/api reads, and its layouts' reads.
 * @param {readonly PreloadRoute[]} routes
 * @param {Record<string, { js: string[], css: string[] }>} pageFiles
 * @param {Readonly<Record<string, string>>} paramPatterns
 * @returns {Record<string, PagePreload>}
 */
export function preloadMap(routes, pageFiles, paramPatterns) {
  /** @type {Record<string, PagePreload>} */
  const out = {};
  /**
   * @param {readonly PreloadRoute[]} list
   * @param {string} parent
   * @param {string[]} layoutData
   */
  const walk = (list, parent, layoutData) => {
    for (const route of list) {
      if (route.path === "*") continue;
      const path = route.index || route.path === undefined ? parent : joinPath(parent, route.path);
      const data = [...(route.data ?? [])];
      for (const item of data) checkDataPath(item, path, paramPatterns);
      if (route.children?.length) {
        if (route.page) throw new Error(`Route ${path} has children and a page module`);
        // A layout's reads come with every page under it.
        walk(route.children, path, [...layoutData, ...data]);
        continue;
      }
      if (!route.page) throw new Error(`The page ${path} has no page module`);
      const files = pageFiles[`src/${route.page}.tsx`];
      if (!files) throw new Error(`The build has no chunk for ${route.page} (page ${path})`);
      if (out[path]) throw new Error(`Two pages have the URL ${path}`);
      out[path] = { js: [...files.js], css: [...files.css], data, layout_data: [...layoutData] };
    }
  };
  walk(routes, "/", []);
  return Object.fromEntries(Object.entries(out).sort(([a], [b]) => (a < b ? -1 : 1)));
}

/**
 * @param {string} item
 * @param {string} path
 * @param {Readonly<Record<string, string>>} paramPatterns
 */
function checkDataPath(item, path, paramPatterns) {
  if (!DATA_PATH.test(item) || (item.split("?")[0] ?? "").split("/").some((p) => p === "." || p === "..")) {
    throw new Error(`Bad /admin/api read ${JSON.stringify(item)} for ${path}`);
  }
  const routeParams = new Set(path.split("/").filter((p) => p.startsWith(":")).map((p) => p.slice(1)));
  for (const name of (item.split("?")[0] ?? "").split("/").filter((p) => p.startsWith(":")).map((p) => p.slice(1))) {
    if (!routeParams.has(name)) throw new Error(`${JSON.stringify(item)} uses :${name}, which ${path} doesn't have`);
    if (!paramPatterns[name]) throw new Error(`:${name} has no PARAM_PATTERNS entry`);
  }
}

/**
 * @param {string} parent
 * @param {string} path
 */
function joinPath(parent, path) {
  if (path.startsWith("/")) return path === "/" ? "/" : path.replace(/\/+$/, "");
  const joined = `${parent.replace(/\/+$/, "")}/${path}`.replace(/\/+$/, "");
  return joined === "" ? "/" : joined;
}
