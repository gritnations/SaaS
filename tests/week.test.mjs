// Tests for the Today screen's "This week" card. Run with: node --test tests/week.test.mjs
//
// What these tests establish: the server's figures are read by name; an answer with a figure missing, negative,
// fractional or not a number gives nothing, rather than zeros; the comparison with last week reads correctly for
// more, fewer and the same.

import assert from "node:assert/strict";
import { test } from "node:test";

import { comparison, returningLine, weekFigures } from "../site/assets/week-model.js";

const answer = {
  week_start: "2026-12-07",
  bookings: 7,
  bookings_last_week: 5,
  cancelled: 1,
  paid_online_minor: 2400,
  due_at_venue_minor: 0,
  returning_customers: 2,
};

test("the server's figures are read by name", () => {
  assert.deepEqual(weekFigures(answer), {
    bookings: 7,
    bookingsLastWeek: 5,
    cancelled: 1,
    paidOnline: 2400,
    dueAtVenue: 0,
    returning: 2,
  });
});

test("a broken answer gives nothing rather than zeros", () => {
  for (const bad of [null, undefined, "x", {}, { ...answer, cancelled: undefined }]) {
    assert.equal(weekFigures(bad), null);
  }
  for (const value of [-1, 1.5, "7", null]) {
    assert.equal(weekFigures({ ...answer, bookings: value }), null);
  }
});

test("the comparison with last week reads correctly", () => {
  assert.equal(comparison(7, 5), "2 more than last week");
  assert.equal(comparison(1, 4), "3 fewer than last week");
  assert.equal(comparison(0, 0), "Same as last week");
  assert.equal(comparison(3, 0), "3 more than last week");
});

test("the returning customers line reads correctly", () => {
  assert.equal(returningLine(0), "No returning customers yet");
  assert.equal(returningLine(1), "1 returning customer");
  assert.equal(returningLine(4), "4 returning customers");
});
