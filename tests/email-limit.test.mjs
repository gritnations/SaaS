import assert from "node:assert/strict";
import { test } from "node:test";
import { limitBanner } from "../site/assets/email-limit.js";

test("no banner below 80 percent or without a limit", () => {
  assert.equal(limitBanner({ sent: 79, limit: 100, state: "ok" }), null);
  assert.equal(limitBanner({ sent: 5, limit: null, state: "ok" }), null);
});

test("near the limit it gives both numbers and what will happen", () => {
  assert.equal(
    limitBanner({ sent: 80, limit: 100, state: "near" }),
    "You've used 80 of your 100 customer emails this month. Reminders will stop when you reach 100.",
  );
});

test("at the limit it says reminders are paused and what still goes", () => {
  const words = limitBanner({ sent: 103, limit: 100, state: "reached" });
  assert.match(words, /limit of 100 customer emails/);
  assert.match(words, /Reminders are paused/);
  assert.match(words, /Confirmations and cancellations are still sent/);
});

test("at the limit it says how many reminders due now are held back, and nothing when none or unknown", () => {
  const base = { sent: 100, limit: 100, state: "reached" };
  assert.match(
    limitBanner({ ...base, held: 1 }),
    /paused until next month\. 1 reminder due now is being held back\. Confirmations/,
  );
  assert.match(limitBanner({ ...base, held: 4 }), /4 reminders due now are being held back\./);
  for (const held of [0, undefined, -2, "3", 1.5]) {
    assert.doesNotMatch(limitBanner({ ...base, held }), /held back/);
  }
});

test("an answer that is not understood shows nothing", () => {
  for (const data of [null, {}, { sent: "80", limit: 100, state: "near" }, { sent: -1, limit: 100, state: "near" }]) {
    assert.equal(limitBanner(data), null);
  }
});
