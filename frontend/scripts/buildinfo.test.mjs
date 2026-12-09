import { describe, expect, it } from "vitest";
import { addBuildMeta, chunkGraph, computeBuildId, inlineScripts, pagePaths, scriptHash } from "./buildinfo.mjs";
import { checkSizes, CHUNK_LIMIT, FIRST_LOAD_LIMIT, PAGE_LIMIT } from "./check-size.mjs";

describe("inlineScripts", () => {
  it("finds scripts without src, exactly as written", () => {
    const html = '<script>\n  a();\n</script><script type="module" src="/x.js"></script><SCRIPT >b()</SCRIPT>';
    expect(inlineScripts(html)).toEqual(["\n  a();\n", "b()"]);
  });
});

describe("scriptHash", () => {
  it("matches the CSP hash format", () => {
    expect(scriptHash("")).toBe("47DEQpj8HBSa+/TImW+5JCeuQeRkm5NMpJWZG3hSuFU=");
    expect(scriptHash("é")).toBe("SplVfkAzw1Od4utlRyAXytX5VX96BiWgnxw/biumnEw=");
  });
});

describe("computeBuildId", () => {
  it("depends on names and contents, not order", () => {
    const a = computeBuildId([["a.js", Buffer.from("1")], ["b.js", Buffer.from("2")]]);
    expect(computeBuildId([["b.js", Buffer.from("2")], ["a.js", Buffer.from("1")]])).toBe(a);
    expect(computeBuildId([["a.js", Buffer.from("1")], ["b.js", Buffer.from("3")]])).not.toBe(a);
    expect(computeBuildId([["c.js", Buffer.from("1")], ["b.js", Buffer.from("2")]])).not.toBe(a);
    expect(a).toMatch(/^[0-9a-f]{20}$/);
  });
});

describe("addBuildMeta", () => {
  it("adds the meta tag after the charset", () => {
    expect(addBuildMeta('<head><meta charset="utf-8"></head>', "abc1")).toBe(
      '<head><meta charset="utf-8">\n  <meta name="act-ci-build" content="abc1"></head>',
    );
    expect(() => addBuildMeta('<meta charset="utf-8">', '"><script>')).toThrow();
    expect(() => addBuildMeta("<head></head>", "abc")).toThrow();
  });
});

describe("chunkGraph", () => {
  /** @type {import("./buildinfo.mjs").ViteManifest} */
  const manifest = {
    "index.html": { file: "assets/index-1.js", isEntry: true, imports: ["_vendor"], dynamicImports: ["src/pages/Home.tsx", "src/pages/Runs.tsx"], css: ["assets/index-1.css"] },
    _vendor: { file: "assets/vendor-1.js" },
    "src/pages/Home.tsx": { file: "assets/Home-1.js", isDynamicEntry: true, imports: ["_vendor", "_shared"] },
    "src/pages/Runs.tsx": { file: "assets/Runs-1.js", isDynamicEntry: true, imports: ["_shared", "_table"], css: ["assets/Runs-1.css"], dynamicImports: ["src/pages/Home.tsx"] },
    _shared: { file: "assets/shared-1.js", css: ["assets/shared-1.css", "assets/index-1.css"] },
    _table: { file: "assets/table-1.js", imports: ["_shared", "_vendor"] },
  };

  it("splits the first load from lazy chunks, and works out what each page adds", () => {
    expect(chunkGraph(manifest)).toEqual({
      entry: "assets/index-1.js",
      firstLoadJs: ["assets/index-1.js", "assets/vendor-1.js"],
      firstLoadCss: ["assets/index-1.css"],
      lazyJs: ["assets/Home-1.js", "assets/Runs-1.js", "assets/shared-1.js", "assets/table-1.js"],
      css: ["assets/Runs-1.css", "assets/index-1.css", "assets/shared-1.css"],
      pages: {
        // Its chunk and its static imports, without what the first load already has, and
        // without what it only imports dynamically.
        "src/pages/Home.tsx": { js: ["assets/Home-1.js", "assets/shared-1.js"], css: ["assets/shared-1.css"] },
        "src/pages/Runs.tsx": {
          js: ["assets/Runs-1.js", "assets/shared-1.js", "assets/table-1.js"],
          css: ["assets/Runs-1.css", "assets/shared-1.css"],
        },
      },
    });
  });
});

describe("checkSizes", () => {
  /**
   * @param {Record<string, number>} sizes gzipped size of each file
   * @param {Partial<import("./check-size.mjs").SizeManifest>} [parts]
   * @returns {import("./check-size.mjs").SizeManifest}
   */
  const manifest = (sizes, parts = {}) => ({
    first_load_js: ["a.js"],
    first_load_css: [],
    lazy_js: ["b.js"],
    css: [],
    pages: { "src/pages/B.tsx": { js: ["b.js"], css: [] } },
    files: Object.fromEntries(Object.entries(sizes).map(([file, gzip_bytes]) => [file, { gzip_bytes }])),
    ...parts,
  });

  it("passes at the limits and fails above them", () => {
    expect(checkSizes(manifest({ "a.js": FIRST_LOAD_LIMIT, "b.js": CHUNK_LIMIT })).failures).toEqual([]);
    expect(checkSizes(manifest({ "a.js": FIRST_LOAD_LIMIT + 1, "b.js": CHUNK_LIMIT })).failures).toHaveLength(1);
    // The chunk and the page that is only that chunk.
    expect(checkSizes(manifest({ "a.js": 1, "b.js": CHUNK_LIMIT + 1 })).failures).toHaveLength(2);
  });

  it("counts first-load CSS in the first-load budget", () => {
    const sizes = { "a.js": FIRST_LOAD_LIMIT - 10, "a.css": 11, "b.js": 1 };
    const result = checkSizes(manifest(sizes, { first_load_css: ["a.css"], css: ["a.css"] }));
    expect(result.firstLoad).toBe(FIRST_LOAD_LIMIT + 1);
    expect(result.failures).toEqual([expect.stringMatching(/^First load is/)]);
  });

  it("limits what a page loads in all, not just its own chunk", () => {
    // Each file is within the chunk limit, but the page needs all three.
    const sizes = { "a.js": 1, "b.js": 20 * 1024, "shared.js": 20 * 1024, "b.css": 11 * 1024 };
    const result = checkSizes(
      manifest(sizes, {
        lazy_js: ["b.js", "shared.js"],
        css: ["b.css"],
        pages: { "src/pages/B.tsx": { js: ["b.js", "shared.js"], css: ["b.css"] } },
      }),
    );
    expect(PAGE_LIMIT).toBe(50 * 1024);
    expect(result.failures).toEqual([expect.stringMatching(/^Page src\/pages\/B\.tsx loads 51\.0 KB/)]);
  });

  it("fails when a size or a list is missing", () => {
    expect(() => checkSizes({ ...manifest({ "a.js": 1, "b.js": 1 }), files: {} })).toThrow();
    const { pages: _pages, ...withoutPages } = manifest({ "a.js": 1, "b.js": 1 });
    expect(() => checkSizes(/** @type {any} */ (withoutPages))).toThrow();
  });
});

describe("pagePaths", () => {
  it("lists leaf and index routes with their full paths, without the catch-all", () => {
    const routes = [
      {
        path: "/",
        children: [
          { index: true },
          { path: "runs", children: [{ index: true }, { path: ":runId" }] },
          { children: [{ path: "repos/:repoId/limits" }] },
          { path: "/tokens/" },
          { path: "*" },
        ],
      },
    ];
    expect(pagePaths(routes)).toEqual(["/", "/repos/:repoId/limits", "/runs", "/runs/:runId", "/tokens"]);
  });

  it("refuses routes the server can't serve", () => {
    for (const path of ["runs/:id?", "files/*", "a b", "x-:id"]) {
      expect(() => pagePaths([{ path: "/", children: [{ path }] }]), path).toThrow();
    }
  });
});
