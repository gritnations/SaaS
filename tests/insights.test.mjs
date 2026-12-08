// Tests for the Insights screen's wording. Run with: node --test tests/insights.test.mjs
//
// What these tests establish: a complete answer is read field by field; a missing or wrong value shows nothing
// rather than zeros; the comparison names the period's length; the dates carry both years only across a new year;
// the most booked services keep the server's order, with an empty list allowed and a wrong entry refused; and the
// busy times take the quietest only from open days and hours, name ties and say when nothing is quieter.

import assert from "node:assert/strict";
import { test } from "node:test";

import { busyRows, PERIODS, periodComparison, periodDates, periodFigures } from "../site/assets/insights-model.js";

const answer = {
  weeks: 4,
  first_day: "2026-11-09",
  last_day: "2026-12-06",
  bookings: 30,
  bookings_previous: 24,
  cancelled: 2,
  paid_online_minor: 9600,
  due_at_venue_minor: 4800,
  returning_customers: 11,
  top_services: [
    { name: "Consultation", bookings: 18 },
    { name: "Review", bookings: 12 },
  ],
  by_weekday: [0, 1, 2, 3, 4, 5, 6].map((weekday) => ({ weekday, open: weekday > 0, bookings: weekday })),
  by_hour: [{ hour: 9, open: true, bookings: 21 }],
};

test("a complete answer is read field by field", () => {
  assert.deepEqual(PERIODS, [4, 13, 52]);
  assert.deepEqual(periodFigures(answer), {
    weeks: 4,
    firstDay: "2026-11-09",
    lastDay: "2026-12-06",
    bookings: 30,
    bookingsPrevious: 24,
    cancelled: 2,
    paidOnline: 9600,
    payAtVenue: 4800,
    returning: 11,
    topServices: [
      { name: "Consultation", bookings: 18 },
      { name: "Review", bookings: 12 },
    ],
    days: [0, 1, 2, 3, 4, 5, 6].map((at) => ({ at, open: at > 0, bookings: at })),
    hours: [{ at: 9, open: true, bookings: 21 }],
  });
});

test("a missing or wrong value shows nothing", () => {
  for (const field of Object.keys(answer)) {
    assert.equal(periodFigures({ ...answer, [field]: undefined }), null, field);
  }
  for (const wrong of [
    { weeks: 5 },
    { weeks: "4" },
    { first_day: "9 November" },
    { bookings: -1 },
    { cancelled: 1.5 },
  ]) {
    assert.equal(periodFigures({ ...answer, ...wrong }), null, JSON.stringify(wrong));
  }
  assert.equal(periodFigures(null), null);
});

test("no services is allowed, a wrong entry shows nothing", () => {
  assert.deepEqual(periodFigures({ ...answer, top_services: [] }).topServices, []);
  for (const entry of [null, { name: "", bookings: 1 }, { name: "A", bookings: 0 }, { name: "A", bookings: "2" }]) {
    assert.equal(periodFigures({ ...answer, top_services: [entry] }), null, JSON.stringify(entry));
  }
  assert.equal(periodFigures({ ...answer, top_services: "Consultation" }), null);
});

test("a day that does not exist shows nothing", () => {
  for (const day of ["2026-13-01", "2026-13-99", "2026-02-31", "2026-11-31", "2026-00-10"]) {
    assert.equal(periodFigures({ ...answer, first_day: day }), null, day);
    assert.equal(periodFigures({ ...answer, last_day: day }), null, day);
  }
  assert.notEqual(periodFigures({ ...answer, first_day: "2028-02-29" }), null);
});

test("the comparison names the period's length", () => {
  assert.equal(periodComparison(30, 24, 4), "6 more than the 4 weeks before");
  assert.equal(periodComparison(24, 25, 13), "1 fewer than the 13 weeks before");
  assert.equal(periodComparison(0, 0, 52), "Same as the 52 weeks before");
});

test("the dates carry both years only across a new year", () => {
  assert.equal(periodDates("2026-11-09", "2026-12-06"), "9 November to 6 December 2026");
  assert.equal(periodDates("2025-12-08", "2026-12-06"), "8 December 2025 to 6 December 2026");
});

test("wrong busy times show nothing", () => {
  const day = { weekday: 0, open: true, bookings: 1 };
  assert.equal(periodFigures({ ...answer, by_weekday: answer.by_weekday.slice(1) }), null);
  assert.equal(periodFigures({ ...answer, by_weekday: Array(7).fill(day) }), null);
  for (const entry of [null, { hour: 24, open: true, bookings: 1 }, { hour: 9, bookings: 1 }]) {
    assert.equal(periodFigures({ ...answer, by_hour: [entry] }), null, JSON.stringify(entry));
  }
});

test("the quietest comes only from open days and hours", () => {
  const days = [0, 1, 2, 3, 4, 5, 6].map((at) => ({ at, open: at === 1 || at === 2, bookings: [5, 3, 1][at] ?? 0 }));
  const hours = [
    { at: 8, open: false, bookings: 0 },
    { at: 11, open: true, bookings: 4 },
    { at: 12, open: true, bookings: 2 },
    { at: 23, open: false, bookings: 5 },
  ];
  assert.deepEqual(busyRows(days, hours), [
    ["Busiest day", "Sunday · 5 bookings"],
    ["Quietest day", "Tuesday · 1 booking"],
    ["Busiest time", "11\u00a0pm–12\u00a0am · 5 bookings"],
    ["Quietest time", "12–1\u00a0pm · 2 bookings"],
  ]);
});

test("ties are named, a flat week has nothing quieter and an empty period has no rows", () => {
  const week = (open, bookings) => [0, 1, 2, 3, 4, 5, 6].map((at) => ({ at, open, bookings }));
  assert.deepEqual(busyRows(week(true, 2), []).slice(0, 2), [
    ["Busiest day", "Monday, Tuesday and 5 more · 2 bookings each"],
    ["Quietest day", "No quieter day"],
  ]);
  assert.equal(busyRows(week(false, 2), [])[1][1], "–");
  assert.deepEqual(busyRows(week(true, 0), []), []);
});
