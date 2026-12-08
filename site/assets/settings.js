// Owner Settings screen: booking rules, the meeting link and reminders. Business details are on the Your account
// screen. All text reaches the page through textContent.

import { limitBanner } from "./email-limit.js";
import { notice, owner, startOwnerPage } from "./owner.js";
import {
  EARLY_CHOICES,
  HEADING_MAX,
  INTRO_MAX,
  NOTE_MAX,
  previewFrom,
  reminderChanges,
  reminderForm,
  sampleBody,
  saveProblem,
  testOutcome,
  wordingProblem,
} from "./reminder-model.js";

const input = (id) => document.getElementById(id);
const WORDING_BOXES = [
  ["r-heading", HEADING_MAX],
  ["r-intro", INTRO_MAX],
  ["r-note", NOTE_MAX],
];
let slug = "";
let reminderPlan = false;
let queued = 0;
let previewCount = 0;

/**
 * Read a box as a number. An empty box is not a number: Number("") would give 0.
 * @param {string} id The field id.
 * @returns {number} The number, or NaN.
 */
function numberIn(id) {
  const text = input(id).value.trim();
  return text === "" ? NaN : Number(text);
}

/**
 * Read a number of hours as minutes.
 * @param {string} id The field id.
 * @returns {number} The minutes, or NaN.
 */
function hoursToMinutes(id) {
  const value = numberIn(id);
  return Number.isFinite(value) ? Math.round(value * 60) : NaN;
}

/**
 * Show minutes as hours, without trailing zeros.
 * @param {number} minutes The minutes.
 * @returns {string} The hours.
 */
function minutesToHours(minutes) {
  return String(Math.round((minutes / 60) * 100) / 100);
}

/**
 * Fill the form from the saved settings.
 * @param {object} s The settings.
 */
function fillForm(s) {
  input("s-meeting").value = s.meeting_link || "";
  input("s-notice").value = minutesToHours(s.notice_minutes);
  input("s-window").value = String(s.window_days);
  input("s-break").value = String(s.break_minutes);
  input("s-cancel").value = minutesToHours(s.cancel_cutoff_minutes);
  input("s-move").value = minutesToHours(s.move_cutoff_minutes);
}

/**
 * Save the form. Only the rules and the meeting link are sent, so the business details are left as they are.
 * @param {SubmitEvent} event The submit event.
 */
async function save(event) {
  event.preventDefault();
  const body = {
    meeting_link: input("s-meeting").value.trim(),
    notice_minutes: hoursToMinutes("s-notice"),
    window_days: numberIn("s-window"),
    break_minutes: numberIn("s-break"),
    cancel_cutoff_minutes: hoursToMinutes("s-cancel"),
    move_cutoff_minutes: hoursToMinutes("s-move"),
  };
  if (body.meeting_link && !body.meeting_link.startsWith("https://")) {
    return notice("settings-msg", "The meeting link must start with https://.");
  }
  const numbers = ["notice_minutes", "window_days", "break_minutes", "cancel_cutoff_minutes", "move_cutoff_minutes"];
  if (numbers.some((key) => !Number.isFinite(body[key]) || body[key] < 0)) {
    return notice("settings-msg", "Fill in every booking rule with a number.");
  }
  input("save-settings").disabled = true;
  const result = await owner(`/businesses/${slug}/settings`, { method: "PATCH", body });
  input("save-settings").disabled = false;
  if (result.status === 200 && result.data) {
    fillForm(result.data);
    notice("settings-msg", "Settings saved. Your booking page uses them now.", true);
    return;
  }
  notice(
    "settings-msg",
    result.status === 422
      ? "Check the values: hours 0–720, days 1–365, a break of 0–240 minutes, and a meeting link starting with https://."
      : "Your settings couldn't be saved right now. Please try again.",
  );
}

/** Warn the owner when this month's customer emails are running out. Silent if the count can't be read. */
async function loadEmailLimit() {
  const result = await owner(`/businesses/${slug}/email-usage`);
  const words = result.status === 200 ? limitBanner(result.data) : null;
  if (!words) return;
  input("email-limit").textContent = words;
  input("email-limit").hidden = false;
}

/** Start the page. */
async function start() {
  const page = await startOwnerPage("settings");
  if (!page) return;
  slug = page.slug;
  loadEmailLimit();
  const result = await owner(`/businesses/${slug}/settings`);
  if (result.status !== 200 || !result.data) {
    notice("settings-msg", "Your settings couldn't load. Refresh the page to try again.");
    input("save-settings").disabled = true;
    return;
  }
  fillForm(result.data);
  input("settings-form").addEventListener("submit", save);
  loadReminders();
}

/**
 * Show the reminder settings. Without the paid plans, the earlier reminder is shown off and can't be changed.
 * @param {{allowed: boolean, day: boolean, early: boolean, hours: number, note: string, heading: string,
 *   intro: string}} form The form values.
 */
function fillReminders(form) {
  reminderPlan = form.allowed;
  input("r-day").checked = form.day;
  input("r-early").checked = form.early;
  input("r-hours").value = String(form.hours);
  input("r-heading").value = form.heading;
  input("r-intro").value = form.intro;
  input("r-note").value = form.note;
  for (const id of ["r-early", "r-hours"]) input(id).disabled = !form.allowed;
  input("r-upgrade").hidden = form.allowed;
  countWords();
}

/** Show how many characters each wording box has. */
function countWords() {
  for (const [id, max] of WORDING_BOXES) input(`${id}-count`).textContent = `${input(id).value.length} / ${max}`;
}

/**
 * Read the wording boxes.
 * @returns {{heading: string, intro: string, note: string}} The words as typed.
 */
function typedWords() {
  return { heading: input("r-heading").value, intro: input("r-intro").value, note: input("r-note").value };
}

/**
 * Show the sample reminder for the words as typed. Words the server would refuse are not sent; the frame keeps the
 * last good sample. Answers that arrive out of order are dropped.
 */
async function showPreview() {
  const words = typedWords();
  if (wordingProblem(words)) return;
  const mine = ++previewCount;
  const body = sampleBody(words.note, words.heading, words.intro);
  const result = await owner(`/businesses/${slug}/reminders/preview`, { method: "POST", body });
  if (mine !== previewCount) return;
  const shown = previewFrom(result.status, result.data);
  if (!shown) return;
  input("r-subject").textContent = shown.subject;
  input("r-preview").srcdoc = shown.html;
}

/** Show the sample again shortly after the owner stops typing. */
function queuePreview() {
  const mine = ++queued;
  setTimeout(() => {
    if (mine === queued) showPreview();
  }, 500);
}

/** Send the sample reminder to the owner's own sign-in address. */
async function sendTest() {
  const words = typedWords();
  const problem = wordingProblem(words);
  if (problem) return notice("test-msg", problem);
  input("send-test").disabled = true;
  const body = sampleBody(words.note, words.heading, words.intro);
  const result = await owner(`/businesses/${slug}/reminders/test`, { method: "POST", body });
  input("send-test").disabled = false;
  const outcome = testOutcome(result.status, result.data);
  notice("test-msg", outcome.text, outcome.good);
}

/**
 * Save the reminder settings. Only reminder fields are sent.
 * @param {SubmitEvent} event The submit event.
 */
async function saveReminders(event) {
  event.preventDefault();
  const form = {
    allowed: reminderPlan,
    day: input("r-day").checked,
    early: input("r-early").checked,
    hours: Number(input("r-hours").value),
    ...typedWords(),
  };
  const problem = wordingProblem(form);
  if (problem) return notice("reminders-msg", problem);
  input("save-reminders").disabled = true;
  const result = await owner(`/businesses/${slug}/reminders`, { method: "PATCH", body: reminderChanges(form) });
  input("save-reminders").disabled = false;
  const saved = result.status === 200 ? reminderForm(result.data) : null;
  if (saved) {
    fillReminders(saved);
    notice("reminders-msg", "Reminders saved. They apply to bookings from now on.", true);
    return;
  }
  notice("reminders-msg", saveProblem(result.status, result.data));
}

/** Load the reminder settings and show the Reminders section. */
async function loadReminders() {
  for (const choice of EARLY_CHOICES) {
    const option = document.createElement("option");
    option.value = String(choice.hours);
    option.textContent = choice.label;
    input("r-hours").append(option);
  }
  input("reminders-form").hidden = false;
  const result = await owner(`/businesses/${slug}/reminders`);
  const form = result.status === 200 ? reminderForm(result.data) : null;
  if (!form) {
    notice("reminders-msg", "Your reminders couldn't load. Refresh the page to try again.");
    input("save-reminders").disabled = true;
    return;
  }
  fillReminders(form);
  for (const [id] of WORDING_BOXES) {
    input(id).addEventListener("input", countWords);
    input(id).addEventListener("input", queuePreview);
  }
  input("send-test").addEventListener("click", sendTest);
  showPreview();
  input("reminders-form").addEventListener("submit", saveReminders);
}

start();
