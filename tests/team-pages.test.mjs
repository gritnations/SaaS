// Tests for the team screens' rules. Run with: node --test tests/team-pages.test.mjs
//
// What these tests establish: staff may open only Today, Bookings, Services, Opening hours and Your account; the owner's menu is
// unchanged apart from Team; an invitation secret is accepted only if it looks like one the server makes; the four
// switches are named as the API names them; an invitation's status reads clearly; and the menu groups keep each
// role to its own screens without empty headings.

import assert from "node:assert/strict";
import { test } from "node:test";

import {
  STAFF_PAGES,
  SWITCHES,
  groupMenu,
  invitationStatus,
  menuFor,
  secretFrom,
  staffMayOpen,
} from "../site/assets/team-model.js";

const MENU = [
  ["today", "Today", "/app/"],
  ["bookings", "Bookings", "/app/bookings/"],
  ["customers", "Customers", "/app/customers/"],
  ["services", "Services", "/app/services/"],
  ["hours", "Opening hours", "/app/hours/"],
  ["payments", "Payments", "/app/payments/"],
  ["look", "Page design", "/app/look/"],
  ["insights", "Insights", "/app/insights/"],
  ["team", "Team", "/app/team/"],
  ["settings", "Settings", "/app/settings/"],
];

test("staff may open only the four looking screens and Your account", () => {
  assert.deepEqual(STAFF_PAGES, ["today", "bookings", "services", "hours", "account"]);
  for (const page of STAFF_PAGES) assert.equal(staffMayOpen(page), true, page);
  for (const page of ["customers", "payments", "look", "insights", "team", "settings", "plan", "more", "", "setup"]) {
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

const GROUPS = [
  { title: "", keys: ["today", "bookings", "customers"] },
  { title: "Your business", keys: ["services", "hours", "look", "payments"] },
  { title: "Manage", keys: ["insights", "team", "settings"] },
];

const shape = (groups) => groups.map(({ title, items }) => [title, items.map(([key]) => key)]);

test("the owner sees every group, in order, with every screen", () => {
  assert.deepEqual(shape(groupMenu("owner", MENU, GROUPS)), [
    ["", ["today", "bookings", "customers"]],
    ["Your business", ["services", "hours", "look", "payments"]],
    ["Manage", ["insights", "team", "settings"]],
  ]);
});

test("staff see only their screens, and a group left empty for them has no heading", () => {
  assert.deepEqual(shape(groupMenu("staff", MENU, GROUPS)), [
    ["", ["today", "bookings"]],
    ["Your business", ["services", "hours"]],
  ]);
});

test("a screen missing from the menu is skipped, not shown blank", () => {
  const groups = [{ title: "Extra", keys: ["today", "nowhere"] }];
  assert.deepEqual(shape(groupMenu("owner", MENU, groups)), [["Extra", ["today"]]]);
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
