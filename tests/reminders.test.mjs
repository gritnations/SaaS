// Tests for the Settings screen's reminders. Run with: node --test tests/reminders.test.mjs
//
// What these tests establish: the server's settings become the form's values, and an answer in the wrong shape gives
// none; the earlier reminder shows as off and is never sent when the plan doesn't include it; the note is checked for
// length, line breaks and addresses as the server does; an empty note clears it; save failures get the right words.

import assert from "node:assert/strict";
import { test } from "node:test";

import {
  EARLY_CHOICES,
  HEADING_MAX,
  INTRO_MAX,
  NOTE_MAX,
  noteProblem,
  previewFrom,
  reminderChanges,
  reminderForm,
  reminderRows,
  sampleBody,
  saveProblem,
  testOutcome,
  wordingProblem,
} from "../site/assets/reminder-model.js";

const paid = { early_allowed: true, day_enabled: true, early_enabled: true, early_hours: 72, note: "Bring your card." };

test("the server's settings become the form's values", () => {
  const words = { note: "Bring your card.", heading: "", intro: "" };
  assert.deepEqual(reminderForm(paid), { allowed: true, day: true, early: true, hours: 72, ...words });
  const own = reminderForm({ ...paid, heading: "Your visit", intro: "see you tomorrow" });
  assert.deepEqual([own.heading, own.intro], ["Your visit", "see you tomorrow"]);
  assert.equal(reminderForm({ ...paid, heading: null }).heading, "");
  assert.equal(reminderForm({ ...paid, note: null }).note, "");
});

test("the timing choices are the three the server accepts", () => {
  assert.deepEqual(
    EARLY_CHOICES.map((choice) => choice.hours),
    [48, 72, 168],
  );
});

test("on a plan without the earlier reminder it shows as off", () => {
  assert.equal(reminderForm({ ...paid, early_allowed: false }).early, false);
});

test("an answer in the wrong shape gives no form", () => {
  for (const bad of [null, undefined, "x", { ...paid, day_enabled: "yes" }, { ...paid, early_hours: 24 }]) {
    assert.equal(reminderForm(bad), null);
  }
  assert.equal(reminderForm({ ...paid, note: 5 }), null);
  assert.equal(reminderForm({ ...paid, heading: 5 }), null);
  assert.equal(reminderForm({ ...paid, intro: [] }), null);
});

test("the earlier reminder is sent only when the plan includes it", () => {
  const form = { allowed: true, day: false, early: true, hours: 168, note: "  Hi  ", heading: " Visit ", intro: "" };
  const words = { day_enabled: false, note: "Hi", heading: "Visit", intro: "" };
  assert.deepEqual(reminderChanges(form), { ...words, early_enabled: true, early_hours: 168 });
  assert.deepEqual(reminderChanges({ ...form, allowed: false }), words);
});

test("an empty note is sent as empty, which clears it", () => {
  const form = { allowed: false, day: true, early: false, hours: 48, note: "   ", heading: " ", intro: "" };
  assert.equal(reminderChanges(form).note, "");
  assert.equal(reminderChanges(form).heading, "");
});

test("a note is checked for length, line breaks and addresses", () => {
  assert.equal(noteProblem("Please arrive five minutes early."), "");
  assert.equal(noteProblem(""), "");
  assert.notEqual(noteProblem("a".repeat(NOTE_MAX + 1)), "");
  assert.equal(noteProblem("a".repeat(NOTE_MAX)), "");
  assert.notEqual(noteProblem("one\ntwo"), "");
  for (const link of ["see https://x.test", "www.example", "visit example.com", "mail me at a@b.co.uk"]) {
    assert.notEqual(noteProblem(link), "", link);
  }
});

test("the heading and opening message are checked like the note, each with its own limit", () => {
  const fine = { heading: "h".repeat(HEADING_MAX), intro: "i".repeat(INTRO_MAX), note: "" };
  assert.equal(wordingProblem(fine), "");
  assert.match(wordingProblem({ ...fine, heading: `${fine.heading}h` }), /heading/);
  assert.match(wordingProblem({ ...fine, intro: `${fine.intro}i` }), /opening message/);
  assert.match(wordingProblem({ ...fine, intro: "visit example.com" }), /opening message/);
  assert.match(wordingProblem({ ...fine, note: "www.example" }), /note/);
});

test("save failures get words the owner can act on", () => {
  assert.match(saveProblem(422, { problems: [{ field: "heading" }] }), /heading/);
  assert.match(saveProblem(422, { problems: [{ field: "intro" }] }), /opening message/);
  assert.match(saveProblem(422, { detail: "The request is not valid.", problems: [{ field: "note" }] }), /note/);
  assert.match(
    saveProblem(422, { detail: "The request is not valid.", problems: [{ field: "early_hours" }] }),
    /Check/,
  );
  assert.equal(
    saveProblem(422, { detail: "The earlier reminder is part of the paid plans." }),
    "The earlier reminder is part of the paid plans.",
  );
  assert.match(saveProblem(500, null), /couldn't be saved/);
  assert.match(saveProblem(0, null), /couldn't be saved/);
});

const shown = (iso) => `at ${iso}`;
const confirmed = { status: "confirmed", reminder_sent_at: null, reminder_failed: false };

test("a confirmed booking shows when its reminder was sent, that it failed, or that it was not sent", () => {
  assert.deepEqual(reminderRows({ ...confirmed, reminder_sent_at: "2026-10-19T08:30:00+01:00" }, shown), [
    ["Reminder sent", "at 2026-10-19T08:30:00+01:00"],
  ]);
  assert.deepEqual(reminderRows({ ...confirmed, reminder_failed: true }, shown), [["Reminder sent", "Failed"]]);
  assert.deepEqual(reminderRows(confirmed, shown), [["Reminder sent", "Not sent"]]);
});

test("the earlier reminder shows only once it was sent or failed", () => {
  assert.equal(reminderRows(confirmed, shown).length, 1);
  assert.deepEqual(reminderRows({ ...confirmed, reminder_early_sent_at: "2026-10-17T08:30:00+01:00" }, shown)[1], [
    "Earlier reminder sent",
    "at 2026-10-17T08:30:00+01:00",
  ]);
  assert.deepEqual(reminderRows({ ...confirmed, reminder_early_failed: true }, shown)[1], [
    "Earlier reminder sent",
    "Failed",
  ]);
});

test("a booking that is not confirmed, or an answer in the wrong shape, shows no reminder rows", () => {
  assert.deepEqual(reminderRows({ ...confirmed, status: "cancelled" }, shown), []);
  assert.deepEqual(reminderRows(null, shown), []);
});

test("sampleBody sends the words trimmed", () => {
  assert.deepEqual(sampleBody("  Bring ID  ", " Visit ", " see you "), {
    note: "Bring ID",
    heading: "Visit",
    intro: "see you",
  });
  assert.deepEqual(sampleBody(""), { note: "", heading: "", intro: "" });
});

test("previewFrom accepts only a good answer with a subject and body", () => {
  assert.deepEqual(previewFrom(200, { subject: "S", html: "<p>x</p>" }), { subject: "S", html: "<p>x</p>" });
  assert.equal(previewFrom(404, { subject: "S", html: "x" }), null);
  assert.equal(previewFrom(200, { subject: "S" }), null);
  assert.equal(previewFrom(200, null), null);
});

test("testOutcome words each answer and only a sent test is good news", () => {
  const sent = testOutcome(200, { status: "sent", to: "me@example.com" });
  assert.equal(sent.good, true);
  assert.match(sent.text, /me@example\.com/);
  assert.equal(testOutcome(200, { status: "skipped", to: "me@example.com" }).good, false);
  assert.match(testOutcome(200, { status: "skipped", to: "x@example.com" }).text, /isn't switched on/);
  assert.match(testOutcome(429, null).text, /several test emails/);
  assert.equal(testOutcome(422, { detail: "No address." }).text, "No address.");
  assert.match(testOutcome(200, { status: "failed", to: "x@example.com" }).text, /couldn't be sent/);
  assert.match(testOutcome(500, null).text, /couldn't be sent/);
});
