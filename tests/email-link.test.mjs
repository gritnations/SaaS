// Tests for the links in the sign-up confirmation and password reset emails.
// Run with: node --test tests/email-link.test.mjs

import assert from "node:assert/strict";
import { test } from "node:test";

import { emailLinkFrom, sessionFrom, verifyBody } from "../site/assets/email-link.js";

const HASH = "7d5b7b1964cf5d388340a7f04f1dbb5eeb6c7b52ef8270e1737a58d0";

test("a confirmation link is read with its token hash", () => {
  assert.deepEqual(emailLinkFrom(`confirm=${HASH}`), { kind: "confirm", tokenHash: HASH });
});

test("a reset link is read with its token hash", () => {
  assert.deepEqual(emailLinkFrom(`reset=${HASH}`), { kind: "reset", tokenHash: HASH });
});

test("a link next to other values is still read", () => {
  assert.deepEqual(emailLinkFrom(`join=abc&reset=${HASH}`), { kind: "reset", tokenHash: HASH });
});

test("a malformed token hash is kept as an empty one, to be treated as expired", () => {
  for (const value of ["", "short", "has space in it here", "x".repeat(129), "abc<script>def1234567"]) {
    assert.deepEqual(emailLinkFrom(`confirm=${encodeURIComponent(value)}`), { kind: "confirm", tokenHash: "" });
  }
});

test("other addresses hold no email link", () => {
  for (const text of ["", "access_token=a&type=signup", "billing=done", "manage=x.y.z", "go=today", "signin"]) {
    assert.equal(emailLinkFrom(text), null);
  }
});

test("each link asks the identity provider for the matching verify type", () => {
  assert.deepEqual(verifyBody({ kind: "confirm", tokenHash: HASH }), { type: "email", token_hash: HASH });
  assert.deepEqual(verifyBody({ kind: "reset", tokenHash: HASH }), { type: "recovery", token_hash: HASH });
});

test("a successful verify answer gives the session", () => {
  const result = { status: 200, data: { access_token: "a.b.c", refresh_token: "r1", user: {} } };
  assert.deepEqual(sessionFrom(result), { access_token: "a.b.c", refresh_token: "r1" });
});

test("a session without a refresh token keeps an empty one", () => {
  assert.deepEqual(sessionFrom({ status: 200, data: { access_token: "a.b.c" } }), {
    access_token: "a.b.c",
    refresh_token: "",
  });
});

test("a refused, expired or failed verify gives no session", () => {
  for (const result of [
    { status: 403, data: { error_code: "otp_expired" } },
    { status: 400, data: {} },
    { status: 0, data: {} },
    { status: 200, data: {} },
    { status: 200, data: { access_token: "" } },
    { status: 200, data: { access_token: 5 } },
    { status: 200, data: null },
    null,
  ]) {
    assert.equal(sessionFrom(result), null);
  }
});
