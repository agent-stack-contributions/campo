import assert from "node:assert/strict";
import { test } from "node:test";

import { total } from "./total.ts";

test("adds the prices", () => {
  assert.equal(total([2, 3]), 5);
});
