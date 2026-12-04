// Tests for the 12-hour times shown on the pages. Run with: node --test tests/clock.test.mjs

import assert from "node:assert/strict";
import { test } from "node:test";

import { clock, clockAt } from "../public/assets/gn.js";

test("times read on the 12-hour clock with lower-case am and pm", () => {
  assert.equal(clock("00:00"), "12:00 am");
  assert.equal(clock("09:05"), "9:05 am");
  assert.equal(clock("12:00"), "12:00 pm");
  assert.equal(clock("13:15"), "1:15 pm");
  assert.equal(clock("23:59"), "11:59 pm");
});

test("anything that is not HH:MM is shown as it came", () => {
  for (const value of ["", "9:30", "09:30:00", "later"]) assert.equal(clock(value), value);
});

test("an instant is read in the given time zone", () => {
  assert.equal(clockAt("2026-10-26T14:15:00Z", "Europe/London"), "2:15 pm");
  assert.equal(clockAt("2026-07-07T08:30:00Z", "Europe/London"), "9:30 am");
  assert.equal(clockAt("2026-07-07T23:05:00Z", "Europe/London"), "12:05 am");
});
