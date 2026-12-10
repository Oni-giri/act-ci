// After `vite build`: add the build ID to index.html, write .gz copies of JS and CSS, and write
// build-manifest.json (build ID, theme-script hash for the CSP, the app's routes, chunk sizes).
// FastAPI reads the manifest (src/act_ci/spa.py). The routes come from src/routePaths.ts, the
// same data routes.tsx builds the router from, so they can't drift from the app.
import { readdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { join, relative } from "node:path";
import { fileURLToPath } from "node:url";
import { gzipSync, constants } from "node:zlib";
import {
  COMPRESSIBLE,
  MANIFEST_NAME,
  addBuildMeta,
  chunkGraph,
  computeBuildId,
  inlineScripts,
  pagePaths,
  scriptHash,
} from "./buildinfo.mjs";

const dist = fileURLToPath(new URL("../dist/", import.meta.url));
const viteManifestPath = join(dist, ".vite", "manifest.json");

/** @param {string} dir */
function listFiles(dir) {
  return readdirSync(dir, { withFileTypes: true, recursive: true })
    .filter((entry) => entry.isFile())
    .map((entry) => relative(dist, join(entry.parentPath, entry.name)).split("\\").join("/"));
}

const graph = chunkGraph(JSON.parse(readFileSync(viteManifestPath, "utf8")));
// Plain data with no imports, loaded by Node itself (it strips the TypeScript types): no app code
// runs, so the app may use window, document or Vite aliases at module level.
const routePathsUrl = new URL("../src/routePaths.ts", import.meta.url).href;
/** @type {{ routeTree: readonly import("./buildinfo.mjs").RouteLike[] }} */
const { routeTree } = await import(routePathsUrl);
const routes = pagePaths(routeTree);
rmSync(join(dist, ".vite"), { recursive: true, force: true });

const indexPath = join(dist, "index.html");
const builtHtml = readFileSync(indexPath, "utf8");
const scripts = inlineScripts(builtHtml);
if (scripts.length !== 1) {
  throw new Error(`index.html must have exactly one inline script (the theme), found ${scripts.length}`);
}

const served = listFiles(dist).filter((name) => !name.endsWith(".gz") && name !== MANIFEST_NAME);
const buildId = computeBuildId(served.map((name) => /** @type {[string, Buffer]} */ ([name, readFileSync(join(dist, name))])));
const html = addBuildMeta(builtHtml, buildId);
writeFileSync(indexPath, html);

/** @type {Record<string, { bytes: number, gzip_bytes?: number }>} */
const files = {};
for (const name of served.filter((n) => n.startsWith("assets/")).sort()) {
  const content = readFileSync(join(dist, name));
  /** @type {{ bytes: number, gzip_bytes?: number }} */
  const info = { bytes: content.length };
  if (COMPRESSIBLE.test(name)) {
    const gz = gzipSync(content, { level: constants.Z_BEST_COMPRESSION });
    info.gzip_bytes = gz.length;
    // Tiny files can grow when compressed; then the server sends the original.
    if (gz.length < content.length) writeFileSync(join(dist, `${name}.gz`), gz);
  }
  files[name] = info;
}

const manifest = {
  build_id: buildId,
  theme_script_sha256: scriptHash(inlineScripts(html)[0] ?? ""),
  routes,
  entry: graph.entry,
  first_load_js: graph.firstLoadJs,
  first_load_css: graph.firstLoadCss,
  lazy_js: graph.lazyJs,
  css: graph.css,
  pages: graph.pages,
  files,
};
writeFileSync(join(dist, MANIFEST_NAME), `${JSON.stringify(manifest, null, 2)}\n`);
console.log(`Build ${buildId}: ${Object.keys(files).length} assets, manifest written.`);
