// Tests for the Customers screen's wording. Run with: node --test tests/customers.test.mjs
//
// What these tests establish: a complete list is read field by field; a missing or wrong value shows nothing rather
// than an empty list; dates follow the business's time zone; and the count line says when the list is cut short.

import assert from "node:assert/strict";
import { test } from "node:test";

import { customerCount, customerDates, customerList } from "../site/assets/customers-model.js";

const sam = {
  name: "Sam",
  email: "sam@example.com",
  phone: null,
  bookings: 2,
  last_appointment: "2026-10-12T09:00:00Z",
  next_appointment: null,
};

test("a complete list is read field by field", () => {
  assert.deepEqual(customerList({ customers: [sam], more: false }), {
    customers: [
      { name: "Sam", email: "sam@example.com", phone: null, bookings: 2, last: sam.last_appointment, next: null },
    ],
    more: false,
  });
  assert.deepEqual(customerList({ customers: [], more: false }), { customers: [], more: false });
});

test("a missing or wrong value shows nothing", () => {
  for (const field of Object.keys(sam)) {
    assert.equal(customerList({ customers: [{ ...sam, [field]: undefined }], more: false }), null, field);
  }
  for (const wrong of [{ bookings: -1 }, { phone: 5 }, { last_appointment: "soon" }]) {
    assert.equal(customerList({ customers: [{ ...sam, ...wrong }], more: false }), null, JSON.stringify(wrong));
  }
  assert.equal(customerList({ customers: [sam] }), null);
  assert.equal(customerList(null), null);
});

test("dates follow the business's time zone", () => {
  const late = { bookings: 1, last: "2026-06-30T23:30:00Z", next: "2026-12-31T23:30:00Z" };
  assert.deepEqual(customerDates(late, "Europe/London"), ["1 booking", "Last: 1 Jul 2026", "Next: 31 Dec 2026"]);
  assert.deepEqual(customerDates({ bookings: 0, last: null, next: null }, "Europe/London"), ["No confirmed bookings"]);
});

test("the count line says when the list is cut short", () => {
  assert.equal(customerCount(1, false), "1 customer");
  assert.equal(customerCount(0, false), "0 customers");
  assert.equal(customerCount(200, true), "The 200 with the latest appointment dates");
});
