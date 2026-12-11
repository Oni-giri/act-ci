// Guards the foundation's rules, so later pages can't quietly break them.
import { execFileSync } from "node:child_process";
import { readdirSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { pathToFileURL } from "node:url";
import type { RouteObject } from "react-router";
import { describe, expect, it } from "vitest";
import { routeTree } from "./routePaths";
import { buildRoutes, routes } from "./routes";

const SRC = new URL(".", import.meta.url).pathname;

function sourceFiles(dir: string): string[] {
  return readdirSync(join(SRC, dir), { withFileTypes: true, recursive: true })
    .filter((e) => e.isFile() && /\.tsx?$/.test(e.name) && !/\.test\.tsx?$/.test(e.name))
    .map((e) => join(e.parentPath, e.name));
}

function allRoutes(list: RouteObject[]): RouteObject[] {
  return list.flatMap((r) => [r, ...allRoutes(r.children ?? [])]);
}

describe("routes", () => {
  it("loads every page lazily, so pages stay out of the first load", () => {
    const pages = allRoutes(routes).filter((r) => !r.children);
    expect(pages.length).toBeGreaterThan(0);
    for (const page of pages) {
      expect(typeof page.lazy, `route ${page.id}`).toBe("function");
      expect(page.Component, `route ${page.id}`).toBeUndefined();
    }
  });

  it("ends with a not-found page", () => {
    expect(allRoutes(routes).some((r) => r.path === "*")).toBe(true);
  });
});

describe("pages and components (rule 6)", () => {
  it("get data through hooks, never fetch or the API client", () => {
    for (const file of [...sourceFiles("pages"), ...sourceFiles("components")]) {
      const text = readFileSync(file, "utf8");
      expect(text, file).not.toMatch(/\bfetch\s*\(/);
      expect(text, file).not.toMatch(/from\s+["'][./]*lib\/api["']/);
      expect(text, file).not.toMatch(/dangerouslySetInnerHTML/);
    }
  });

  it("send every action through useAction, never TanStack's useMutation (lib/action.ts says why)", () => {
    for (const file of [...sourceFiles("pages"), ...sourceFiles("components"), ...sourceFiles("lib")]) {
      expect(readFileSync(file, "utf8"), file).not.toMatch(/\buseMutation\s*[(<]|\bnew MutationCache\b|import[^;]*\buseMutation\b|\.mutate\(/);
    }
  });

  it("every page, and every page shown in a page's place, sets its title (rule 5)", () => {
    // Page modules (they export the route's Component); a page's own parts live beside them.
    const pages = sourceFiles("pages").filter((f) => /^export function Component\b/m.test(readFileSync(f, "utf8")));
    expect(pages.length).toBeGreaterThan(0);
    const inPlace = ["RouteError.tsx", "BlockedPage.tsx"].map((name) => join(SRC, "components", name));
    for (const file of [...pages, ...inPlace]) expect(readFileSync(file, "utf8"), file).toMatch(/\busePageTitle\(/);
  });

  it("no inline <style> or style attributes in markup (the CSP allows only bundled CSS)", () => {
    for (const file of [...sourceFiles("pages"), ...sourceFiles("components"), ...sourceFiles("lib")]) {
      expect(readFileSync(file, "utf8"), file).not.toMatch(/<style[\s>]|dangerouslySetInnerHTML/);
    }
    expect(readFileSync(join(SRC, "..", "index.html"), "utf8")).not.toMatch(/<style[\s>]|\sstyle=/);
  });

  it("every form checks what's typed itself (noValidate): no browser pop-ups, problems under their fields", () => {
    let forms = 0;
    for (const file of [...sourceFiles("pages"), ...sourceFiles("components")]) {
      for (const tag of readFileSync(file, "utf8").match(/<form\b(?:=>|[^>])*>/g) ?? []) {
        forms += 1;
        expect(tag, file).toMatch(/\snoValidate[\s>]/);
      }
    }
    expect(forms).toBeGreaterThan(10);
  });

  it("style every link: an Omakase class, never the browser's default blue", () => {
    for (const file of [...sourceFiles("pages"), ...sourceFiles("components")]) {
      const text = readFileSync(file, "utf8");
      for (const tag of text.matchAll(/<(a|AppLink)\s[^>]*>/g)) {
        expect(tag[0], file).toMatch(/\bclassName=/);
      }
    }
  });

  it("never import page modules statically", () => {
    for (const file of sourceFiles(".").filter((f) => !f.includes("/pages/"))) {
      expect(readFileSync(file, "utf8"), file).not.toMatch(/^import[^;]*from\s+["']\.{1,2}\/(?:\.\.\/)*pages\//m);
    }
  });
});

describe("the build manifest's routes", () => {
  it("come from routePaths.ts, the same tree the router is built from", async () => {
    const { pagePaths } = await import("../scripts/buildinfo.mjs");
    expect(pagePaths(routeTree)).toEqual([
      "/",
      "/activity",
      "/backup",
      "/github",
      "/impact",
      "/repos",
      "/repos/:repoId/limits",
      "/repos/:repoId/schedules",
      "/runs",
      "/runs/:runId",
      "/tokens",
    ]);
    expect(pagePaths(routes)).toEqual(pagePaths(routeTree));
    const ids = (list: readonly { id?: string; children?: readonly unknown[] }[]): string[] =>
      list.flatMap((r) => [r.id ?? "?", ...ids((r.children ?? []) as typeof list)]);
    expect(ids(routes)).toEqual(ids(routeTree));
  });

  it("routePaths.ts imports nothing, so the build never runs app code", () => {
    const text = readFileSync(join(SRC, "routePaths.ts"), "utf8");
    expect(text).not.toMatch(/^\s*import\b|\bimport\s*\(|^\s*export\s[^;]*\bfrom\s/m);
    const postbuild = readFileSync(join(SRC, "..", "scripts", "postbuild.mjs"), "utf8");
    expect(postbuild).not.toMatch(/runnerImport|["'][^"']*\/routes(?:\.tsx)?["']/);
    expect(postbuild).toMatch(/new URL\("\.\.\/src\/routePaths\.ts"/);
  });

  it("Node reads routePaths.ts by itself, as postbuild does", () => {
    const url = pathToFileURL(join(SRC, "routePaths.ts")).href;
    const out = execFileSync(
      process.execPath,
      ["--input-type=module", "-e", `const m = await import(${JSON.stringify(url)}); console.log(JSON.stringify(m.routeTree));`],
      { encoding: "utf8", stdio: ["ignore", "pipe", "pipe"] },
    );
    expect(JSON.parse(out)).toEqual(JSON.parse(JSON.stringify(routeTree)));
  });

  it("buildRoutes refuses a route without parts", () => {
    expect(() => buildRoutes([{ id: "missing", path: "x" }], {})).toThrow(/missing/);
  });
});
