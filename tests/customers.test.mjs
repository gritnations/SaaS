// Tests for the Customers screen's wording. Run with: node --test tests/customers.test.mjs
//
// What these tests establish: a complete list is read field by field; a missing or wrong value shows nothing rather
// than an empty list; dates follow the business's time zone; and the count line says when the list is cut short.

import assert from "node:assert/strict";
import { test } from "node:test";

import {
  addedMessage,
  bookingDay,
  customerCount,
  customerDates,
  customerHistory,
  customerList,
} from "../site/assets/customers-model.js";

const sam = {
  reference: "ABCDE23456",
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
      {
        reference: "ABCDE23456",
        name: "Sam",
        email: "sam@example.com",
        phone: null,
        bookings: 2,
        last: sam.last_appointment,
        next: null,
      },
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

const booking = {
  reference: "ABCDE23456",
  status: "confirmed",
  service_name: "Consultation",
  label: "10:00 to 10:30 am",
  date: "2026-12-10",
  ends_at: "2026-12-10T10:30:00Z",
  price_minor: 0,
  payment_status: "not_required",
};

test("a customer's page parts coming appointments from the rest", () => {
  const now = Date.parse("2026-12-08T12:00:00Z");
  const later = { ...booking, reference: "LATER23456", date: "2026-12-20", ends_at: "2026-12-20T10:30:00Z" };
  const dropped = { ...later, reference: "GONE234567", status: "cancelled" };
  const past = { ...booking, reference: "PAST234567", date: "2026-11-01", ends_at: "2026-11-01T10:30:00Z" };
  const page = customerHistory(
    { customer: sam, currency: "GBP", bookings: [later, dropped, booking, past], more: false },
    now,
  );
  assert.deepEqual(
    page.coming.map((b) => b.reference),
    ["ABCDE23456", "LATER23456"],
  );
  assert.deepEqual(
    page.earlier.map((b) => b.reference),
    ["GONE234567", "PAST234567"],
  );
});

test("a customer's page with a wrong value shows nothing", () => {
  const good = { customer: sam, currency: "GBP", bookings: [booking], more: false };
  assert.ok(customerHistory(good, 0));
  for (const field of Object.keys(booking)) {
    assert.equal(customerHistory({ ...good, bookings: [{ ...booking, [field]: undefined }] }, 0), null, field);
  }
  assert.equal(customerHistory({ ...good, customer: { ...sam, reference: "a/b" } }, 0), null);
  assert.equal(customerHistory({ ...good, currency: undefined }, 0), null);
  assert.equal(customerHistory(null, 0), null);
});

test("a booking's date is read as written, whatever the device's time zone", () => {
  assert.equal(bookingDay("2026-12-08"), "Tue, 8 Dec 2026");
});

test("the added message says the booking was added even when the page could not refresh", () => {
  assert.equal(addedMessage("ABCDE23456", false, true), "Added ABCDE23456. The customer has been emailed.");
  assert.equal(
    addedMessage("ABCDE23456", true, true),
    "Added ABCDE23456. The customer has been emailed a payment link.",
  );
  const failed = addedMessage("ABCDE23456", false, false);
  assert.ok(failed.startsWith("Added ABCDE23456. The customer has been emailed."));
  assert.ok(failed.includes("reload"));
});
