import { test } from "node:test";
import assert from "node:assert/strict";
import { load } from "./runtime.mjs";
const { groundingWarnings } = await load("grounding");
test("a grounded, missing or malformed report shows no warning", () => {
  for (const report of [undefined, null, "x", {}, { status: "grounded", unknown_ids: [], unsupported_numbers: [] }, { status: "not_applicable", unsupported_numbers: "9" }]) assert.deepEqual(groundingWarnings(report), []);
});
test("every problem is named, not only the most severe one", () => {
  const warnings = groundingWarnings({ status: "invalid_citation", unknown_ids: ["ev_x"], unsupported_numbers: ["1.234", "9,5"] });
  assert.equal(warnings.length, 2);
  assert.match(warnings[0], /ev_x/);
  assert.match(warnings[1], /1\.234; 9,5/);
  assert.equal(groundingWarnings({ status: "uncited", unknown_ids: [], unsupported_numbers: [] }).length, 1);
});
