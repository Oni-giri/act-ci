// Fails when the first load or any lazily loaded page chunk gets too big (gzipped sizes).
// The limits come from the frontend plan's quality gates; never raise them without asking.
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { MANIFEST_NAME } from "./buildinfo.mjs";

export const FIRST_LOAD_LIMIT = 150 * 1024;
export const CHUNK_LIMIT = 50 * 1024;

export function checkSizes(manifest) {
  const size = (file) => {
    const info = manifest.files[file];
    if (!info || info.gzip_bytes === undefined) throw new Error(`No gzipped size for ${file}`);
    return info.gzip_bytes;
  };
  const firstLoad = manifest.first_load_js.reduce((sum, file) => sum + size(file), 0);
  const lines = [];
  const failures = [];
  lines.push(`First load JS: ${kb(firstLoad)} gzipped (limit ${kb(FIRST_LOAD_LIMIT)})`);
  for (const file of manifest.first_load_js) lines.push(`  ${file}: ${kb(size(file))}`);
  if (firstLoad > FIRST_LOAD_LIMIT) failures.push(`First load JS is ${kb(firstLoad)}, over ${kb(FIRST_LOAD_LIMIT)}`);
  lines.push(`Lazy chunks (limit ${kb(CHUNK_LIMIT)} each):`);
  for (const file of manifest.lazy_js) {
    lines.push(`  ${file}: ${kb(size(file))}`);
    if (size(file) > CHUNK_LIMIT) failures.push(`${file} is ${kb(size(file))}, over ${kb(CHUNK_LIMIT)}`);
  }
  for (const file of manifest.css) lines.push(`CSS ${file}: ${kb(size(file))}`);
  return { firstLoad, lines, failures };
}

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
