// Tests for the Plan screen's list of payments and invoices. Run with: node --test tests/invoices.test.mjs
//
// What these tests establish: each invoice from the server becomes one row with its date, amount and status in
// words, in the order the server sent them; a link is kept only when it is an https:// address; an invoice with an
// unknown status, no amount, a bad currency or a bad date is left out; anything that is not a list gives no rows.

import assert from "node:assert/strict";
import { test } from "node:test";

import { STATUS_LABELS, invoiceRows } from "../site/assets/invoice-model.js";

const paid = {
  number: "ABC-0001",
  created: "2026-12-03T10:00:00Z",
  amount_minor: 2900,
  currency: "GBP",
  status: "paid",
  page_url: "https://invoice.stripe.com/i/example",
  pdf_url: "https://pay.stripe.com/invoice/example/pdf",
};

test("an invoice becomes a row with its date, amount and status in words", () => {
  assert.deepEqual(invoiceRows([paid], "UTC"), [
    {
      date: "3 Dec 2026",
      amount: "£29.00",
      status: "Paid",
      page: "https://invoice.stripe.com/i/example",
      pdf: "https://pay.stripe.com/invoice/example/pdf",
    },
  ]);
});

test("every status the server sends has words, and drafts have none", () => {
  assert.deepEqual(Object.keys(STATUS_LABELS).sort(), ["open", "paid", "uncollectible", "void"]);
  assert.equal(invoiceRows([{ ...paid, status: "draft" }], "UTC").length, 0);
});

test("rows keep the server's order", () => {
  const older = { ...paid, created: "2026-11-03T10:00:00Z", status: "void" };
  assert.deepEqual(
    invoiceRows([paid, older], "UTC").map((row) => [row.date, row.status]),
    [
      ["3 Dec 2026", "Paid"],
      ["3 Nov 2026", "Cancelled"],
    ],
  );
});

test("a link that is not https is dropped, and a missing one is empty", () => {
  const [row] = invoiceRows([{ ...paid, page_url: "javascript:alert(1)", pdf_url: null }], "UTC");
  assert.equal(row.page, "");
  assert.equal(row.pdf, "");
});

test("an invoice with a missing amount, bad currency or bad date is left out", () => {
  const bad = [
    { ...paid, amount_minor: "2900" },
    { ...paid, currency: "gbp" },
    { ...paid, created: "not a date" },
    null,
  ];
  assert.equal(invoiceRows(bad, "UTC").length, 0);
});

test("anything other than a list gives no rows", () => {
  assert.deepEqual(invoiceRows(undefined), []);
  assert.deepEqual(invoiceRows({ invoices: [paid] }), []);
});
