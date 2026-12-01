// Tests for the 12-hour times the pages show. Run with: node --test tests/clock.test.mjs
//
// What these tests establish: a 24-hour time from the API is written on the 12-hour clock, including midnight and
// noon, and a moment is read in the business's time zone.

import assert from "node:assert/strict";
import { test } from "node:test";

import { clock, clockAt } from "../public/assets/gn.js";

test("times are written on the 12-hour clock", () => {
  const cases = [
    ["00:00", "12:00 AM"],
    ["00:05", "12:05 AM"],
    ["09:00", "9:00 AM"],
    ["11:59", "11:59 AM"],
    ["12:00", "12:00 PM"],
    ["13:15", "1:15 PM"],
    ["23:45", "11:45 PM"],
  ];
  for (const [given, shown] of cases) assert.equal(clock(given), shown, given);
});

test("a moment is read in the business's time zone", () => {
  const at = new Date("2026-07-07T12:30:00Z");
  assert.equal(clockAt(at, "Europe/London"), "1:30 PM");
  assert.equal(clockAt(at, "Asia/Riyadh"), "3:30 PM");
});
