import { describe, expect, it } from "vitest";
import { addBuildMeta, chunkGraph, computeBuildId, inlineScripts, pagePaths, scriptHash } from "./buildinfo.mjs";
import { checkSizes, CHUNK_LIMIT, FIRST_LOAD_LIMIT } from "./check-size.mjs";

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
  const manifest = {
    "index.html": { file: "assets/index-1.js", isEntry: true, imports: ["_vendor"], dynamicImports: ["src/pages/Home.tsx"], css: ["assets/index-1.css"] },
    _vendor: { file: "assets/vendor-1.js" },
    "src/pages/Home.tsx": { file: "assets/Home-1.js", isDynamicEntry: true, imports: ["_vendor", "_shared"] },
    _shared: { file: "assets/shared-1.js" },
  };

  it("splits first-load JS from lazy chunks", () => {
    expect(chunkGraph(manifest)).toEqual({
      entry: "assets/index-1.js",
      firstLoadJs: ["assets/index-1.js", "assets/vendor-1.js"],
      lazyJs: ["assets/Home-1.js", "assets/shared-1.js"],
      css: ["assets/index-1.css"],
    });
  });
});

describe("checkSizes", () => {
  const manifest = (first, lazy) => ({
    first_load_js: ["a.js"],
    lazy_js: ["b.js"],
    css: [],
    files: { "a.js": { gzip_bytes: first }, "b.js": { gzip_bytes: lazy } },
  });

  it("passes at the limits and fails above them", () => {
    expect(checkSizes(manifest(FIRST_LOAD_LIMIT, CHUNK_LIMIT)).failures).toEqual([]);
    expect(checkSizes(manifest(FIRST_LOAD_LIMIT + 1, CHUNK_LIMIT)).failures).toHaveLength(1);
    expect(checkSizes(manifest(1, CHUNK_LIMIT + 1)).failures).toHaveLength(1);
  });

  it("fails when a size is missing", () => {
    expect(() => checkSizes({ ...manifest(1, 1), files: {} })).toThrow();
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
