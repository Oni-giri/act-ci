// Fails when the first load, a lazily loaded page or any lazy chunk gets too big (gzipped sizes).
// The limits come from the frontend plan's quality gates; never raise them without asking.
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { MANIFEST_NAME } from "./buildinfo.mjs";

/** JS and CSS a first visit downloads. */
export const FIRST_LOAD_LIMIT = 150 * 1024;
/** Each lazily loaded chunk on its own. */
export const CHUNK_LIMIT = 50 * 1024;
/** What opening a page downloads on top of the first load: its chunk, its imports and their CSS. */
export const PAGE_LIMIT = 50 * 1024;

/**
 * The parts of build-manifest.json the size check reads.
 * @typedef {{
 *   first_load_js: string[],
 *   first_load_css: string[],
 *   lazy_js: string[],
 *   css: string[],
 *   pages: Record<string, { js: string[], css: string[] }>,
 *   files: Record<string, { bytes?: number, gzip_bytes?: number }>,
 * }} SizeManifest
 */

/** @param {SizeManifest} manifest */
export function checkSizes(manifest) {
  for (const key of /** @type {const} */ (["first_load_js", "first_load_css", "lazy_js", "css"])) {
    if (!Array.isArray(manifest[key])) throw new Error(`The build manifest has no ${key} list`);
  }
  if (!manifest.pages || typeof manifest.pages !== "object") throw new Error("The build manifest has no pages");
  /** @param {string} file */
  const size = (file) => {
    const gzipBytes = manifest.files[file]?.gzip_bytes;
    if (gzipBytes === undefined) throw new Error(`No gzipped size for ${file}`);
    return gzipBytes;
  };
  /** @param {string[]} files */
  const total = (files) => files.reduce((sum, file) => sum + size(file), 0);
  /** @type {string[]} */
  const lines = [];
  /** @type {string[]} */
  const failures = [];

  const firstLoadFiles = [...manifest.first_load_js, ...manifest.first_load_css];
  const firstLoad = total(firstLoadFiles);
  lines.push(`First load (JS and CSS): ${kb(firstLoad)} gzipped (limit ${kb(FIRST_LOAD_LIMIT)})`);
  lines.push(`  JS ${kb(total(manifest.first_load_js))}, CSS ${kb(total(manifest.first_load_css))}`);
  for (const file of firstLoadFiles) lines.push(`  ${file}: ${kb(size(file))}`);
  if (firstLoad > FIRST_LOAD_LIMIT) failures.push(`First load is ${kb(firstLoad)}, over ${kb(FIRST_LOAD_LIMIT)}`);

  lines.push(`Pages, on top of the first load (limit ${kb(PAGE_LIMIT)} each):`);
  for (const [name, page] of Object.entries(manifest.pages)) {
    const files = [...page.js, ...page.css];
    const cost = total(files);
    lines.push(`  ${name}: ${kb(cost)} (${files.join(", ") || "nothing new"})`);
    if (cost > PAGE_LIMIT) failures.push(`Page ${name} loads ${kb(cost)}, over ${kb(PAGE_LIMIT)}`);
  }

  lines.push(`Lazy chunks (limit ${kb(CHUNK_LIMIT)} each):`);
  for (const file of manifest.lazy_js) {
    lines.push(`  ${file}: ${kb(size(file))}`);
    if (size(file) > CHUNK_LIMIT) failures.push(`${file} is ${kb(size(file))}, over ${kb(CHUNK_LIMIT)}`);
  }
  for (const file of manifest.css) lines.push(`CSS ${file}: ${kb(size(file))}`);
  return { firstLoad, lines, failures };
}

/** @param {number} bytes */
function kb(bytes) {
  return `${(bytes / 1024).toFixed(1)} KB`;
}

if (process.argv[1] === fileURLToPath(import.meta.url)) {
  const path = fileURLToPath(new URL(`../dist/${MANIFEST_NAME}`, import.meta.url));
  const result = checkSizes(JSON.parse(readFileSync(path, "utf8")));
  console.log(result.lines.join("\n"));
  if (result.failures.length) {
    console.error(`\nSize check failed:\n  ${result.failures.join("\n  ")}`);
    process.exit(1);
  }
  console.log("Size check passed.");
}
