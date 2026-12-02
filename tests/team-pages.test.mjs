// Tests for the team screens' rules. Run with: node --test tests/team-pages.test.mjs
//
// What these tests establish: staff may open only Today, Bookings, Services and Opening hours; the owner's menu is
// unchanged apart from Team; an invitation secret is accepted only if it looks like one the server makes; the four
// switches are named as the API names them; and an invitation's status reads clearly.

import assert from "node:assert/strict";
import { test } from "node:test";

import {
  STAFF_PAGES,
  SWITCHES,
  invitationStatus,
  menuFor,
  secretFrom,
  staffMayOpen,
} from "../site/assets/team-model.js";

const MENU = [
  ["today", "Today", "/app/"],
  ["bookings", "Bookings", "/app/bookings/"],
  ["services", "Services", "/app/services/"],
  ["hours", "Opening hours", "/app/hours/"],
  ["payments", "Payments", "/app/payments/"],
  ["look", "Page design", "/app/look/"],
  ["team", "Team", "/app/team/"],
  ["settings", "Settings", "/app/settings/"],
];

test("staff may open only the four looking screens", () => {
  assert.deepEqual(STAFF_PAGES, ["today", "bookings", "services", "hours"]);
  for (const page of STAFF_PAGES) assert.equal(staffMayOpen(page), true, page);
  for (const page of ["payments", "look", "team", "settings", "plan", "more", "", "setup"]) {
    assert.equal(staffMayOpen(page), false, page);
  }
});

test("a staff menu has no Payments, Page design, Team or Settings", () => {
  assert.deepEqual(
    menuFor("staff", MENU).map(([key]) => key),
    ["today", "bookings", "services", "hours"],
  );
  assert.equal(menuFor("owner", MENU).length, MENU.length);
  assert.ok(menuFor("owner", MENU).some(([key]) => key === "team"));
});

test("an invitation secret is read only if it looks like one", () => {
  const good = "A".repeat(43);
  assert.equal(secretFrom(`#${good}`), good);
  assert.equal(secretFrom(good), good);
  for (const bad of ["", "#", "short", `#${good}!`, `#${good} extra`, "x".repeat(201), null, undefined, "#a=b&c=d"]) {
    assert.equal(secretFrom(bad), "", String(bad));
  }
});

test("the switches use the API's names, in the order the owner sees them", () => {
  assert.deepEqual(
    SWITCHES.map((s) => s.key),
    ["add_bookings", "cancel_refund", "request_payment", "manage_days_off"],
  );
  for (const item of SWITCHES) assert.ok(item.label && item.note);
});

test("an invitation says whether it is waiting or has expired", () => {
  const format = new Intl.DateTimeFormat("en-GB", { day: "numeric", month: "long", year: "numeric", timeZone: "UTC" });
  assert.equal(
    invitationStatus({ expired: false, expires_at: "2026-12-08T12:00:00Z" }, format),
    "Waiting for them to accept. The link works until 8 December 2026.",
  );
  assert.match(invitationStatus({ expired: true, expires_at: "2026-11-01T12:00:00Z" }, format), /expired/);
});
