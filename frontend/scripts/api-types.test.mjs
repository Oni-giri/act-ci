import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";
import { generateTypes, SCHEMA_FILE, sha256, staleTypes } from "./api-types.mjs";

describe("generated API types", () => {
  it("src/api/types.ts is what openapi-typescript makes from src/api/openapi.json", async () => {
    expect(await staleTypes()).toBeNull();
  });

  it("the same schema always gives the same text, which records the schema's hash", async () => {
    const schema = readFileSync(SCHEMA_FILE, "utf8");
    const first = await generateTypes(schema);
    expect(await generateTypes(schema)).toBe(first);
    expect(first.split("\n", 1)[0]).toContain(`sha256 ${sha256(schema)}`);
    // Any change to the schema shows.
    const changed = await generateTypes(schema.replace('"version": "1"', '"version": "2"'));
    expect(changed).not.toBe(first);
  });
});
