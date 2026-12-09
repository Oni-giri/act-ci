// Guards the foundation's rules, so later pages can't quietly break them.
import { readdirSync, readFileSync } from "node:fs";
import { join } from "node:path";
import type { RouteObject } from "react-router";
import { describe, expect, it } from "vitest";
import { routes } from "./routes";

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

  it("never import page modules statically", () => {
    for (const file of sourceFiles(".").filter((f) => !f.includes("/pages/"))) {
      expect(readFileSync(file, "utf8"), file).not.toMatch(/^import[^;]*from\s+["']\.{1,2}\/(?:\.\.\/)*pages\//m);
    }
  });
});

describe("the build manifest's routes", () => {
  it("are the app's pages, in a form the server can check", async () => {
    // @ts-expect-error: a plain JS build script without type declarations
    const { pagePaths } = await import("../scripts/buildinfo.mjs");
    expect(pagePaths(routes)).toEqual(["/"]);
  });
});
