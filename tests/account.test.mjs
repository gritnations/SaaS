// Tests for the Your account screen's rules. Run with: node --test tests/account.test.mjs
//
// What these tests establish: the owner sees both parts of the screen and staff only their own details; a new password is refused before it is sent when it is shorter than the sign-up pages
// allow or the two copies differ, and accepted otherwise; the eye button has a hidden and a shown state; a change needs the current password; each refusal from the
// identity provider gets its own words, and an unknown one a general message. Whether staff may open the page is tested with the other
// team rules in team-pages.test.mjs.

import assert from "node:assert/strict";
import { test } from "node:test";

import {
  MIN_PASSWORD,
  accountParts,
  changeProblem,
  eyeState,
  passwordProblem,
  passwordRefusal,
} from "../site/assets/account-model.js";

test("the owner sees both parts, staff only their own details", () => {
  assert.deepEqual(accountParts("owner"), { you: true, business: true });
  assert.deepEqual(accountParts("staff"), { you: true, business: false });
});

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

test("a hidden password is a password field with a Show button, a shown one is text with Hide", () => {
  assert.deepEqual(eyeState(false), { type: "password", pressed: "false", label: "Show password" });
  assert.deepEqual(eyeState(true), { type: "text", pressed: "true", label: "Hide password" });
});

test("a change without the current password is refused before it is sent", () => {
  assert.equal(changeProblem("", "long enough", "long enough"), "Enter your current password.");
  assert.equal(changeProblem("old one", "short", "short"), passwordProblem("short", "short"));
  assert.equal(changeProblem("old one", "long enough", "long enough"), "");
});

test("each refusal from the identity provider gets its own words", () => {
  assert.match(passwordRefusal("same_password"), /different/);
  assert.match(passwordRefusal("weak_password"), /stronger/);
  assert.match(passwordRefusal("reauthentication_needed"), /sign in again/);
  assert.equal(passwordRefusal("current_password_invalid"), "Your current password isn't right.");
  assert.equal(passwordRefusal("current_password_mismatch"), "Your current password isn't right.");
  assert.equal(passwordRefusal("invalid_credentials"), "Your current password isn't right.");
  assert.equal(passwordRefusal("current_password_required"), "Enter your current password.");
  assert.match(passwordRefusal(""), /couldn't be changed/);
  assert.match(passwordRefusal("something_new"), /couldn't be changed/);
});
