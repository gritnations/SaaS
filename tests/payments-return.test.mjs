import assert from "node:assert/strict";
import test from "node:test";

import { returnMessage } from "../site/assets/payments-model.js";

const started = { available: true, connected: true, enabled: false };

test("leaving Stripe early is not reported as details being checked", () => {
  const message = returnMessage("done", started);
  assert.equal(message.ok, false);
  assert.match(message.text, /aren't on yet/);
  assert.match(message.text, /Continue with Stripe/);
  assert.doesNotMatch(message.text, /Thanks/);
});

test("a finished set-up says card payments are on", () => {
  const message = returnMessage("done", { ...started, enabled: true });
  assert.equal(message.ok, true);
  assert.match(message.text, /connected/);
});

test("an expired link asks the owner to carry on", () => {
  assert.match(returnMessage("retry", null).text, /isn't finished yet/);
});

test("nothing is said on an ordinary visit or before the set-up is known", () => {
  assert.equal(returnMessage("", started), null);
  assert.equal(returnMessage("done", null), null);
  assert.equal(returnMessage("done", { available: false }), null);
  assert.equal(returnMessage("done", { available: true, connected: false }), null);
});
