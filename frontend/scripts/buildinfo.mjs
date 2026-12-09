// Shared by postbuild.mjs and check-size.mjs, and tested by buildinfo.test.mjs.
import { createHash } from "node:crypto";

export const MANIFEST_NAME = "build-manifest.json";
export const BUILD_META = "act-ci-build";
export const COMPRESSIBLE = /\.(js|css)$/;

/** Every inline <script> (no src attribute) in an HTML document, as its exact text. */
export function inlineScripts(html) {
  const scripts = [];
  const pattern = /<script\b([^>]*)>([\s\S]*?)<\/script\s*>/gi;
  for (const match of html.matchAll(pattern)) {
    if (!/\bsrc\s*=/i.test(match[1])) scripts.push(match[2]);
  }
  return scripts;
}

/** The CSP source hash of a script: base64 SHA-256 of its UTF-8 text. */
export function scriptHash(text) {
  return createHash("sha256").update(text, "utf8").digest("base64");
}

/** A build ID that changes whenever any served file changes. */
export function computeBuildId(files) {
  const hash = createHash("sha256");
  for (const [name, content] of [...files].sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0))) {
    hash.update(name).update("\0").update(createHash("sha256").update(content).digest()).update("\0");
  }
  return hash.digest("hex").slice(0, 20);
}

/** Adds <meta name="act-ci-build"> after <meta charset>, so the app knows which build it is. */
export function addBuildMeta(html, buildId) {
  if (!/^[0-9a-f]+$/.test(buildId)) throw new Error(`Bad build ID: ${buildId}`);
  const tag = `<meta name="${BUILD_META}" content="${buildId}">`;
  const charset = /<meta charset="utf-8">/i;
  if (!charset.test(html)) throw new Error('index.html needs <meta charset="utf-8">');
  return html.replace(charset, (m) => `${m}\n  ${tag}`);
}

/**
 * The JS a first visit downloads (the entry and everything it imports statically) and the lazily
 * loaded chunks, from Vite's manifest.
 */
export function chunkGraph(viteManifest) {
  const entries = Object.entries(viteManifest);
  const entryKey = entries.find(([, chunk]) => chunk.isEntry)?.[0];
  if (!entryKey) throw new Error("Vite's manifest has no entry");
  const firstLoad = new Set();
  const visit = (key) => {
    const chunk = viteManifest[key];
    if (!chunk || firstLoad.has(chunk.file)) return;
    firstLoad.add(chunk.file);
    for (const imported of chunk.imports ?? []) visit(imported);
  };
  visit(entryKey);
  const css = new Set();
  for (const [, chunk] of entries) for (const file of chunk.css ?? []) css.add(file);
  const lazy = entries
    .map(([, chunk]) => chunk.file)
    .filter((file) => file.endsWith(".js") && !firstLoad.has(file));
  return {
    entry: viteManifest[entryKey].file,
    firstLoadJs: [...firstLoad].sort(),
    lazyJs: [...new Set(lazy)].sort(),
    css: [...css].sort(),
  };
}

/**
 * The URL paths of the app's pages, from its React Router route tree, for the build manifest.
 * The server checks them against its own page list (SPA_PAGE_PATTERNS in src/act_ci/spa.py).
 * Pages are leaf routes (and index routes); the catch-all "*" (not found) isn't a page. Paths
 * use plain text and ":name" parts only, which the server can serve.
 */
export function pagePaths(routes, parent = "/") {
  const paths = new Set();
  for (const route of routes) {
    if (route.path === "*") continue;
    const path = route.path === undefined || route.index ? parent : joinPath(parent, route.path);
    if (route.children?.length) {
      for (const child of pagePaths(route.children, path)) paths.add(child);
      continue;
    }
    for (const part of path.split("/").slice(1)) {
      if (path !== "/" && !/^(?:[A-Za-z0-9._~-]+|:[A-Za-z_][A-Za-z0-9_]*)$/.test(part)) {
        throw new Error(`The server can't serve the route ${JSON.stringify(path)}: use plain text and :name parts`);
      }
    }
    paths.add(path);
  }
  return [...paths].sort();
}

function joinPath(parent, path) {
  if (path.startsWith("/")) return path === "/" ? "/" : path.replace(/\/+$/, "");
  const joined = `${parent.replace(/\/+$/, "")}/${path}`.replace(/\/+$/, "");
  return joined === "" ? "/" : joined;
}
