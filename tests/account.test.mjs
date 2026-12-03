// Tests for the Your account screen's rules. Run with: node --test tests/account.test.mjs
//
// What these tests establish: a new password is refused before it is sent when it is shorter than the sign-up pages
// allow or the two copies differ, and accepted otherwise. Whether staff may open the page is tested with the other
// team rules in team-pages.test.mjs.

import assert from "node:assert/strict";
import { test } from "node:test";

import { MIN_PASSWORD, passwordProblem } from "../site/assets/account-model.js";

test("the shortest password matches the sign-up pages", () => {
  assert.equal(MIN_PASSWORD, 8);
});

test("a short password is refused", () => {
  assert.match(passwordProblem("short", "short"), /at least 8 characters/);
  assert.match(passwordProblem("", ""), /at least 8 characters/);
});

test("two different passwords are refused", () => {
  assert.equal(passwordProblem("long enough 1", "long enough 2"), "The two passwords don't match.");
});

test("a long enough password typed twice is accepted", () => {
  assert.equal(passwordProblem("long enough", "long enough"), "");
  assert.equal(passwordProblem("12345678", "12345678"), "");
});
