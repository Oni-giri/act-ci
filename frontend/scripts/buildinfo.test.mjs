import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { matchPath, matchRoutes } from "react-router";
import { describe, expect, it } from "vitest";
import { addBuildMeta, chunkGraph, computeBuildId, externalStylesheets, inlineScripts, pagePaths, preloadMap, scriptHash } from "./buildinfo.mjs";
import { checkSizes, CHUNK_LIMIT, FIRST_LOAD_LIMIT, loadServerCss, PAGE_LIMIT } from "./check-size.mjs";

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
    "src/early.ts": { file: "assets/early-1.js", isEntry: true },
  };

  it("splits the first load from lazy chunks, and works out what each page adds", () => {
    expect(chunkGraph(manifest)).toEqual({
      entry: "assets/index-1.js",
      // Firefox and WebKit load it first (spa.py): it counts toward the first load.
      early: "assets/early-1.js",
      firstLoadJs: ["assets/early-1.js", "assets/index-1.js", "assets/vendor-1.js"],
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

  it("needs the index.html entry and a one-file early script", () => {
    const { "src/early.ts": _early, ...noEarly } = manifest;
    expect(() => chunkGraph(noEarly)).toThrow("no src/early.ts entry");
    const { "index.html": _index, ...noIndex } = manifest;
    expect(() => chunkGraph(noIndex)).toThrow("no index.html entry");
    for (const extra of [{ imports: ["_vendor"] }, { dynamicImports: ["src/pages/Home.tsx"] }, { css: ["assets/x.css"] }]) {
      const early = { file: "assets/early-1.js", isEntry: true, ...extra };
      expect(() => chunkGraph({ ...manifest, "src/early.ts": early })).toThrow("must be one file");
    }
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

  it("counts the server's stylesheets (omakase.css) in the first load too", () => {
    const serverCss = [{ name: "/ui-assets/omakase/css/omakase.css", gzip_bytes: 11, bytes: 40 }];
    const result = checkSizes(manifest({ "a.js": FIRST_LOAD_LIMIT - 10, "b.js": 1 }), serverCss);
    expect(result.firstLoad).toBe(FIRST_LOAD_LIMIT + 1);
    expect(result.failures).toEqual([expect.stringMatching(/^First load is/)]);
    expect(result.lines.join("\n")).toContain("/ui-assets/omakase/css/omakase.css: 0.0 KB");
  });

  it("fails when a size or a list is missing", () => {
    expect(() => checkSizes({ ...manifest({ "a.js": 1, "b.js": 1 }), files: {} })).toThrow();
    const { pages: _pages, ...withoutPages } = manifest({ "a.js": 1, "b.js": 1 });
    expect(() => checkSizes(/** @type {any} */ (withoutPages))).toThrow();
  });
});

describe("pagePaths", () => {
  /** @typedef {import("./buildinfo.mjs").RouteLike} RouteLike */

  /** @type {Record<string, RouteLike[]>} */
  const trees = {
    "layout with only a param child": [{ path: "/", children: [{ index: true }, { path: "runs", children: [{ path: ":runId" }] }, { path: "*" }] }],
    "layout with an index child": [{ path: "/", children: [{ path: "runs", children: [{ index: true }, { path: ":runId" }] }] }],
    "param layout with children": [
      { path: "/", children: [{ path: "repos/:repoId", children: [{ path: "limits" }, { path: "schedules" }] }, { path: "*" }] },
    ],
    "pathless layouts": [
      { path: "/", children: [{ children: [{ path: "tokens" }, { children: [{ index: true }, { path: "activity" }] }] }, { path: "*" }] },
    ],
    "root without index": [{ path: "/", children: [{ path: "runs" }, { path: "*" }] }],
    "absolute child paths": [{ path: "/", children: [{ path: "/backup", children: [{ path: "restore" }] }] }],
    "deep nesting": [
      { path: "/", children: [{ path: "a", children: [{ path: ":b", children: [{ index: true }, { path: "c", children: [{ path: ":d" }] }] }] }] },
    ],
  };

  /**
   * URLs worth asking about: every page path with its parameters filled in, plus one part more
   * or less, and some that match nothing.
   * @param {string[]} paths
   */
  function urlsFor(paths) {
    const urls = new Set(["/", "/nope", "/nope/deeper", "/runs/1/2/3"]);
    for (const path of paths) {
      const url = path.replace(/:[A-Za-z_][A-Za-z0-9_]*/g, "p1");
      urls.add(url);
      urls.add(`${url === "/" ? "" : url}/extra`);
      urls.add(url.split("/").slice(0, -1).join("/") || "/");
    }
    return [...urls];
  }

  for (const [name, tree] of Object.entries(trees)) {
    it(`serves exactly the URLs React Router shows a page for: ${name}`, () => {
      const paths = pagePaths(tree);
      for (const url of urlsFor(paths)) {
        const matches = matchRoutes(/** @type {any} */ (tree), url);
        const appPage = !!matches && matches.length > 0 && matches[matches.length - 1]?.route.path !== "*";
        const served = paths.some((path) => matchPath({ path, end: true }, url) !== null);
        expect(served, `${url} (paths: ${paths.join(", ")})`).toBe(appPage);
      }
    });
  }

  it("lists layouts' own paths, index routes at their parent's path, and not the catch-all", () => {
    expect(pagePaths(/** @type {RouteLike[]} */ (trees["layout with only a param child"]))).toEqual(["/", "/runs", "/runs/:runId"]);
    expect(pagePaths(/** @type {RouteLike[]} */ (trees["pathless layouts"]))).toEqual(["/", "/activity", "/tokens"]);
  });

  it("refuses routes the server can't serve", () => {
    for (const path of ["runs/:id?", "files/*", "a b", "x-:id"]) {
      expect(() => pagePaths([{ path: "/", children: [{ path }] }]), path).toThrow();
    }
  });
});

describe("server stylesheets", () => {
  it("finds the stylesheets index.html loads from the server, not the app's own", () => {
    const html =
      '<link rel="stylesheet" href="/ui-assets/omakase/css/omakase.css?v=3">' +
      '<link rel="icon" href="/ui-assets/act-ci-mark.svg">' +
      '<link rel="stylesheet" crossorigin href="/ui-assets/app/assets/index-AbCd1234.css">';
    expect(externalStylesheets(html)).toEqual(["/ui-assets/omakase/css/omakase.css?v=3"]);
  });

  it("index.html links the server's one Omakase stylesheet, at its version, and the size check counts it", () => {
    const html = readFileSync(new URL("../index.html", import.meta.url), "utf8");
    const version = readFileSync(new URL("../../src/act_ci/static/omakase/VERSION", import.meta.url), "utf8").split(" ")[0];
    expect(externalStylesheets(html)).toEqual([`/ui-assets/omakase/css/omakase.css?v=${version}`]);
    const css = loadServerCss(html, fileURLToPath(new URL("../../src/act_ci/static/", import.meta.url)));
    expect(css.map((c) => c.name)).toEqual(["/ui-assets/omakase/css/omakase.css"]);
    // Not bundled a second time.
    const main = readFileSync(new URL("../src/main.tsx", import.meta.url), "utf8");
    expect(main).not.toMatch(/omakase\.css/);
  });

  it("measures a real server stylesheet from the repository, and fails when it's missing", () => {
    const html = '<link rel="stylesheet" href="/ui-assets/omakase/css/omakase.css">';
    const css = loadServerCss(html, fileURLToPath(new URL("../../src/act_ci/static/", import.meta.url)));
    expect(css.map((c) => c.name)).toEqual(["/ui-assets/omakase/css/omakase.css"]);
    expect(css[0]?.bytes).toBeGreaterThan(10_000);
    expect(css[0]?.gzip_bytes).toBeGreaterThan(1_000);
    expect(() => loadServerCss('<link rel="stylesheet" href="/ui-assets/nope.css">', "/nonexistent/")).toThrow();
    expect(() => loadServerCss('<link rel="stylesheet" href="https://cdn.example/x.css">', "/nonexistent/")).toThrow();
  });
});

describe("preloadMap", () => {
  const files = {
    "src/pages/A.tsx": { js: ["assets/A-1.js", "assets/shared-1.js"], css: ["assets/shared-1.css"] },
    "src/pages/B.tsx": { js: ["assets/B-1.js"], css: [] },
  };
  const patterns = { id: "[0-9]+" };
  const tree = [
    {
      path: "/",
      data: ["/session"],
      children: [
        { index: true, page: "pages/A", data: ["/a?limit=5"] },
        { id: "layout", data: ["/shell"], children: [{ path: "b/:id", page: "pages/B", data: ["/b/:id"] }] },
        { path: "*", page: "pages/NotFound" },
      ],
    },
  ];

  it("gives each page its files, its own reads and its layouts' reads", () => {
    expect(preloadMap(tree, files, patterns)).toEqual({
      "/": { js: ["assets/A-1.js", "assets/shared-1.js"], css: ["assets/shared-1.css"], data: ["/a?limit=5"], layout_data: ["/session"] },
      "/b/:id": { js: ["assets/B-1.js"], css: [], data: ["/b/:id"], layout_data: ["/session", "/shell"] },
    });
  });

  it.each([
    ["a layout with a page module", [{ path: "/", page: "pages/A", children: [{ index: true, page: "pages/A" }] }], /children and a page module/],
    ["a page without a module", [{ path: "/x" }], /no page module/],
    ["a module the build has no chunk for", [{ path: "/x", page: "pages/C" }], /no chunk for pages\/C/],
    ["two pages at one URL", [{ path: "/x", page: "pages/A" }, { path: "/x", page: "pages/B" }], /Two pages/],
    ["a read outside the API's paths", [{ path: "/x", page: "pages/A", data: ["//evil.example/x"] }], /Bad \/admin\/api read/],
    ["a read with a dot segment", [{ path: "/x", page: "pages/A", data: ["/a/../b"] }], /Bad \/admin\/api read/],
    ["markup in a read", [{ path: "/x", page: "pages/A", data: ['/a"><b>'] }], /Bad \/admin\/api read/],
    ["a parameter the route doesn't have", [{ path: "/x", page: "pages/A", data: ["/a/:id"] }], /doesn't have/],
    ["a parameter without a pattern", [{ path: "/x/:other", page: "pages/A", data: ["/a/:other"] }], /no PARAM_PATTERNS/],
  ])("refuses %s", (_name, routes, message) => {
    expect(() => preloadMap(routes, files, patterns)).toThrow(message);
  });

  it("agrees with the real routes and pagePaths", async () => {
    const { routeTree, PARAM_PATTERNS } = await import("../src/routePaths");
    const pages = Object.fromEntries(
      [...JSON.stringify(routeTree).matchAll(/"page":"([^"]+)"/g)].map(([, m]) => [`src/${m}.tsx`, { js: [`assets/${m}.js`], css: [] }]),
    );
    expect(Object.keys(preloadMap(routeTree, pages, PARAM_PATTERNS))).toEqual(pagePaths(routeTree));
  });
});
