// Tests for the plan picked at sign-up. Run with: node --test tests/start-plan.test.mjs

import assert from "node:assert/strict";
import { test } from "node:test";

import { START_PLANS, START_PLAN_TEXT, readStartPlan } from "../site/assets/start-plan.js";

test("each offered plan is read as it is", () => {
  for (const plan of START_PLANS) assert.equal(readStartPlan(plan), plan);
});

test("anything else is read as no choice", () => {
  for (const value of [undefined, null, "", "Pro", "enterprise", "toString", "__proto__", 1, ["pro"], {}]) {
    assert.equal(readStartPlan(value), "");
  }
});

test("every offered plan has its wording", () => {
  assert.deepEqual(Object.keys(START_PLAN_TEXT), START_PLANS);
});
