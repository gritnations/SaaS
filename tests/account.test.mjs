// Tests for the Your account screen's rules. Run with: node --test tests/account.test.mjs
//
// What these tests establish: the owner sees both parts of the screen and staff only their own details; a new password is refused
// before it is sent when it is shorter than 8 characters, lacks a lower case letter, a capital, a number or one of the identity
// provider's symbols, or the two copies differ, and accepted otherwise; the strength bars follow those rules; a weak-password refusal
// repeats the rules, or names a breach; the eye button has a hidden and a shown state; a change needs the current password; each
// refusal from the identity provider gets its own words, and an unknown one a general message. Whether staff may open the page is tested with the other
// team rules in team-pages.test.mjs.

import assert from "node:assert/strict";
import { test } from "node:test";

import {
  MIN_PASSWORD,
  PASSWORD_HINT,
  accountParts,
  changeProblem,
  eyeState,
  newPasswordProblem,
  passwordProblem,
  passwordRefusal,
  strengthLevel,
  weakPasswordMessage,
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

test("each missing kind of character is named", () => {
  assert.equal(newPasswordProblem("ABCDEF1!"), "Your password needs a lower case letter.");
  assert.equal(newPasswordProblem("abcdef1!"), "Your password needs a capital letter.");
  assert.equal(newPasswordProblem("Abcdefg!"), "Your password needs a number.");
  assert.equal(newPasswordProblem("Abcdefg1"), "Your password needs a symbol, such as ! or #.");
  assert.equal(
    newPasswordProblem("long enough words"),
    "Your password needs a capital letter, a number and a symbol, such as ! or #.",
  );
});

test("only the identity provider's symbols count", () => {
  assert.match(newPasswordProblem("Abc defg1"), /a symbol/);
  assert.match(newPasswordProblem("Abcdéfg1£"), /a symbol/);
  for (const symbol of "!@#$%^&*()_+-=[]{};'\\:\"|<>?,./`~") {
    assert.equal(newPasswordProblem(`Abcdefg1${symbol}`), "", symbol);
  }
});

test("a password meeting every rule is accepted", () => {
  assert.equal(newPasswordProblem("Abcdef1!"), "");
  assert.equal(newPasswordProblem("Correct Horse 9!"), "");
});

test("two different passwords are refused", () => {
  assert.equal(passwordProblem("Long enough 1!", "Long enough 2!"), "The two passwords don't match.");
});

test("a password missing a rule is refused even when typed twice", () => {
  assert.equal(passwordProblem("long enough", "long enough"), newPasswordProblem("long enough"));
  assert.equal(passwordProblem("12345678", "12345678"), newPasswordProblem("12345678"));
});

test("a password meeting every rule typed twice is accepted", () => {
  assert.equal(passwordProblem("Long enough 1!", "Long enough 1!"), "");
});

test("the strength bars follow the rules", () => {
  assert.equal(strengthLevel(""), 0);
  assert.equal(strengthLevel("Ab1!"), 1);
  assert.equal(strengthLevel("long enough words"), 2);
  assert.equal(strengthLevel("Abcdef1!"), 3);
});

test("a weak-password refusal repeats the rules, or names a breach", () => {
  assert.equal(PASSWORD_HINT, "At least 8 characters, with upper and lower case letters, a number and a symbol.");
  assert.equal(weakPasswordMessage(undefined), `Choose a stronger password. ${PASSWORD_HINT}`);
  assert.equal(
    weakPasswordMessage({ weak_password: { reasons: ["characters"] } }),
    `Choose a stronger password. ${PASSWORD_HINT}`,
  );
  assert.match(weakPasswordMessage({ weak_password: { reasons: ["pwned"] } }), /data breach/);
});

test("a hidden password is a password field with a Show button, a shown one is text with Hide", () => {
  assert.deepEqual(eyeState(false), { type: "password", pressed: "false", label: "Show password" });
  assert.deepEqual(eyeState(true), { type: "text", pressed: "true", label: "Hide password" });
});

test("a change without the current password is refused before it is sent", () => {
  assert.equal(changeProblem("", "Long enough 1!", "Long enough 1!"), "Enter your current password.");
  assert.equal(changeProblem("old one", "short", "short"), passwordProblem("short", "short"));
  assert.equal(changeProblem("old one", "Long enough 1!", "Long enough 1!"), "");
});

test("each refusal from the identity provider gets its own words", () => {
  assert.match(passwordRefusal("same_password"), /different/);
  assert.match(passwordRefusal("weak_password"), /stronger/);
  assert.match(passwordRefusal("weak_password", { weak_password: { reasons: ["pwned"] } }), /data breach/);
  assert.match(passwordRefusal("reauthentication_needed"), /sign in again/);
  assert.equal(passwordRefusal("current_password_invalid"), "Your current password isn't right.");
  assert.equal(passwordRefusal("current_password_mismatch"), "Your current password isn't right.");
  assert.equal(passwordRefusal("invalid_credentials"), "Your current password isn't right.");
  assert.equal(passwordRefusal("current_password_required"), "Enter your current password.");
  assert.match(passwordRefusal(""), /couldn't be changed/);
  assert.match(passwordRefusal("something_new"), /couldn't be changed/);
});
