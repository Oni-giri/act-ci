// The app is browser code: its type check must not know Node's APIs, and `npm run typecheck`
// must still check the Node side (vite.config.ts, scripts/ and these tests).
import { readFileSync } from "node:fs";
import { join } from "node:path";
import ts from "typescript";
import { describe, expect, it } from "vitest";

const ROOT = new URL("..", import.meta.url).pathname;

function parse(name: string): ts.ParsedCommandLine {
  const { config, error } = ts.readConfigFile(join(ROOT, name), ts.sys.readFile);
  expect(error).toBeUndefined();
  return ts.parseJsonConfigFileContent(config, ts.sys, ROOT);
}

/** Type-checks one made-up module in src/ with a config, and returns the error messages. */
function checkProbe(parsed: ts.ParsedCommandLine, source: string): string[] {
  const probe = join(ROOT, "src", "__probe__.ts");
  const host = ts.createCompilerHost(parsed.options);
  const getSourceFile = host.getSourceFile.bind(host);
  const fileExists = host.fileExists.bind(host);
  host.getSourceFile = (name, language, ...rest) =>
    name === probe ? ts.createSourceFile(name, source, language) : getSourceFile(name, language, ...rest);
  host.fileExists = (name) => name === probe || fileExists(name);
  const program = ts.createProgram([probe], parsed.options, host);
  return ts.getPreEmitDiagnostics(program).map((d) => ts.flattenDiagnosticMessageText(d.messageText, "\n"));
}

describe("type checking", () => {
  it("keeps Node's types out of the app's code", () => {
    const app = parse("tsconfig.json");
    expect(app.options.types).toEqual(["vite/client"]);
    const outside = app.fileNames.filter((f) => !f.includes("/src/") || /\.test\.tsx?$/.test(f));
    expect(outside).toEqual([]);
    const errors = checkProbe(app, "export const mode: string | undefined = process.env.NODE_ENV;\n");
    expect(errors.join("\n")).toMatch(/Cannot find name 'process'/);
    expect(checkProbe(app, "export const path: string = window.location.pathname;\n")).toEqual([]);
  });

  it("checks vite.config.ts, the build scripts and the tests with Node's types", () => {
    const node = parse("tsconfig.node.json");
    expect(node.options.types).toEqual(["node"]);
    const files = node.fileNames.map((f) => f.slice(ROOT.length));
    expect(files).toContain("vite.config.ts");
    expect(files).toContain("scripts/postbuild.mjs");
    expect(files).toContain("scripts/check-size.mjs");
    expect(files).toContain("src/tsconfig.test.ts");
    expect(checkProbe(node, "export const mode: string | undefined = process.env.NODE_ENV;\n")).toEqual([]);
  });

  it("runs both from npm run typecheck", () => {
    const pkg = JSON.parse(readFileSync(join(ROOT, "package.json"), "utf8")) as { scripts: Record<string, string> };
    expect(pkg.scripts.typecheck).toBe("tsc -p tsconfig.json && tsc -p tsconfig.node.json");
  });
});
