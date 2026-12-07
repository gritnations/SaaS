// The Settings screen's reminders: turns the server's reminder settings into the form, and the form into the changes
// to send. Kept apart from the page so it can be tested without a browser.

/** How early the earlier reminder can be, in hours, with the words shown for each. */
export const EARLY_CHOICES = [
  { hours: 48, label: "2 days before" },
  { hours: 72, label: "3 days before" },
  { hours: 168, label: "1 week before" },
];

/** The longest note the server accepts. */
export const NOTE_MAX = 200;

/** The longest heading the server accepts. */
export const HEADING_MAX = 60;

/** The longest opening message the server accepts. */
export const INTRO_MAX = 200;

// The same kinds of address the server refuses in reminder wording: a scheme, "www." or a name ending in a common domain.
const LINK =
  /:\/\/|\bwww\.|\b[a-z0-9-]+\.(?:com|co|uk|net|org|io|app|link|ly|me|info|biz|sa|ae|eg|xyz|shop|site|online)\b/i;

/**
 * Turn the server's reminder settings into what the form shows.
 * @param {object} settings The answer from GET /reminders.
 * @returns {{allowed: boolean, day: boolean, early: boolean, hours: number, note: string, heading: string,
 *   intro: string} | null} The form values, or null when the answer is not in the expected shape.
 */
export function reminderForm(settings) {
  if (!settings || typeof settings !== "object") return null;
  const { early_allowed: allowed, day_enabled: day, early_enabled: early, early_hours: hours, note } = settings;
  const { heading = null, intro = null } = settings;
  if (typeof allowed !== "boolean" || typeof day !== "boolean" || typeof early !== "boolean") return null;
  if (!EARLY_CHOICES.some((choice) => choice.hours === hours)) return null;
  if ([note, heading, intro].some((text) => text !== null && typeof text !== "string")) return null;
  const words = { note: note || "", heading: heading || "", intro: intro || "" };
  return { allowed, day, early: allowed && early, hours, ...words };
}

/**
 * Check a note the way the server will, so the owner hears about a problem before saving.
 * @param {string} note The note as typed.
 * @returns {string} A message for the owner, or "" when the note is fine.
 */
export function noteProblem(note) {
  return textProblem(note, "note", NOTE_MAX);
}

/**
 * Check the heading, opening message and note, in the order they appear in the email.
 * @param {{heading?: string, intro?: string, note: string}} words The words as typed.
 * @returns {string} The first problem, or "" when all are fine.
 */
export function wordingProblem({ heading = "", intro = "", note }) {
  return (
    textProblem(heading, "heading", HEADING_MAX) ||
    textProblem(intro, "opening message", INTRO_MAX) ||
    noteProblem(note)
  );
}

/**
 * Check one piece of reminder wording.
 * @param {string} value The words as typed.
 * @param {string} name What the owner calls the box.
 * @param {number} max The longest allowed.
 * @returns {string} A message for the owner, or "" when it is fine.
 */
function textProblem(value, name, max) {
  const text = value.trim();
  if (text.length > max) return `Keep the ${name} to ${max} characters.`;
  if (/[\r\n]/.test(text)) return `Keep the ${name} to one line.`;
  if (LINK.test(text)) return `The ${name} can't include a web or email address.`;
  return "";
}

/**
 * Build the changes to send. The earlier reminder is sent only when the plan includes it, because the server refuses
 * it otherwise. An empty note clears it; an empty heading or message restores the standard wording.
 * @param {{allowed: boolean, day: boolean, early: boolean, hours: number, note: string}} form The form values.
 * @returns {object} The PATCH body.
 */
export function reminderChanges(form) {
  const body = { day_enabled: form.day, ...sampleBody(form.note, form.heading, form.intro) };
  if (form.allowed) {
    body.early_enabled = form.early;
    body.early_hours = form.hours;
  }
  return body;
}

/**
 * Pick the words to show when saving fails.
 * @param {number} status The HTTP status.
 * @param {object | null} data The answer.
 * @returns {string} The message.
 */
export function saveProblem(status, data) {
  if (status === 422 && data && Array.isArray(data.problems)) {
    const names = { heading: "heading", intro: "opening message", note: "note" };
    const refused = data.problems.find((problem) => problem && Object.hasOwn(names, problem.field));
    if (refused) {
      return `The ${names[refused.field]} couldn't be saved. Use one line of plain text with no web or email address.`;
    }
    return "Check your reminder choices and try again.";
  }
  if (status === 422 && data && typeof data.detail === "string") return data.detail;
  return "Your reminders couldn't be saved right now. Please try again.";
}

/**
 * The reminder rows shown in a booking's details: when each reminder was sent, or that it was not or failed.
 * @param {object} booking The booking, as the server sends it.
 * @param {(iso: string) => string} format Turns a time into the words shown.
 * @returns {Array<[string, string]>} Label and value pairs. None for a booking that is not confirmed. The earlier
 *   reminder shows only once it was sent or failed, because most bookings never get one.
 */
export function reminderRows(booking, format) {
  if (!booking || booking.status !== "confirmed") return [];
  const value = (sentAt, failed) => (sentAt ? format(sentAt) : failed ? "Failed" : "Not sent");
  const rows = [["Reminder sent", value(booking.reminder_sent_at, booking.reminder_failed === true)]];
  if (booking.reminder_early_sent_at || booking.reminder_early_failed === true) {
    rows.push(["Earlier reminder sent", value(booking.reminder_early_sent_at, booking.reminder_early_failed === true)]);
  }
  return rows;
}

/**
 * Build the body for the sample reminder and the test email: the words as typed, whether or not they are saved.
 * @param {string} note The note as typed.
 * @param {string} [heading] The heading as typed.
 * @param {string} [intro] The opening message as typed.
 * @returns {{note: string, heading: string, intro: string}} The POST body.
 */
export function sampleBody(note, heading = "", intro = "") {
  return { note: note.trim(), heading: heading.trim(), intro: intro.trim() };
}

/**
 * Read the answer to a preview request.
 * @param {number} status The HTTP status.
 * @param {object | null} data The answer.
 * @returns {{subject: string, html: string} | null} What to show, or null when the answer is not usable.
 */
export function previewFrom(status, data) {
  if (status !== 200 || !data || typeof data.subject !== "string" || typeof data.html !== "string") return null;
  return { subject: data.subject, html: data.html };
}

/**
 * Pick the words to show after a test email was asked for.
 * @param {number} status The HTTP status.
 * @param {object | null} data The answer.
 * @returns {{text: string, good: boolean}} The message, and whether it is good news.
 */
export function testOutcome(status, data) {
  if (status === 429) {
    return { text: "You've sent several test emails. Please try again in a little while.", good: false };
  }
  if (status === 422 && data && typeof data.detail === "string") return { text: data.detail, good: false };
  if (status === 200 && data && data.status === "sent" && typeof data.to === "string") {
    return { text: `Test email sent to ${data.to}. It can take a minute to arrive.`, good: true };
  }
  if (status === 200 && data && data.status === "skipped") {
    return { text: "Email isn't switched on here, so nothing was sent.", good: false };
  }
  return { text: "The test email couldn't be sent right now. Please try again.", good: false };
}
