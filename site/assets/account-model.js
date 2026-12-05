// The rules behind the Your account screen, and the password rules every page that sets a password shares. Pure: no
// page, no network. The identity provider decides whether a password is accepted, and the server decides who may
// change the business; this only keeps the pages from offering what they would refuse.

/**
 * Which parts of the Your account screen a person sees. Staff see only their own details; the business details are
 * the owner's, and the server refuses staff the settings route as well.
 * @param {string} role "owner" or "staff".
 * @returns {{you: boolean, business: boolean}} The parts to show.
 */
export function accountParts(role) {
  return { you: true, business: role === "owner" };
}

/** The shortest password the sign-up and reset pages accept. It matches the identity provider's setting. */
export const MIN_PASSWORD = 8;

/** What every page that sets a password tells the person. */
export const PASSWORD_HINT = "At least 8 characters, with upper and lower case letters, a number and a symbol.";

/**
 * The kinds of character a password needs, one of each, as the identity provider counts them: its symbols are this
 * fixed list, so a space or an accented letter does not count as a symbol.
 */
const PASSWORD_RULES = [
  { need: "a lower case letter", has: /[a-z]/ },
  { need: "a capital letter", has: /[A-Z]/ },
  { need: "a number", has: /[0-9]/ },
  { need: "a symbol, such as ! or #", has: /[!@#$%^&*()_+\-=[\]{};'\\:"|<>?,./`~]/ },
];

/**
 * Check a new password against the identity provider's rules, so the page can say what is missing before sending it.
 * @param {string} password The new password.
 * @returns {string} What is wrong, or "" when it meets every rule.
 */
export function newPasswordProblem(password) {
  if (password.length < MIN_PASSWORD) return `Your password needs at least ${MIN_PASSWORD} characters.`;
  const missing = PASSWORD_RULES.filter((rule) => !rule.has.test(password)).map((rule) => rule.need);
  if (!missing.length) return "";
  const list = missing.length === 1 ? missing[0] : `${missing.slice(0, -1).join(", ")} and ${missing.at(-1)}`;
  return `Your password needs ${list}.`;
}

/**
 * How many strength bars to fill: none when empty, one when too short, two when long enough but missing a rule,
 * three when it meets every rule.
 * @param {string} password The password typed so far.
 * @returns {number} 0 to 3.
 */
export function strengthLevel(password) {
  if (!password) return 0;
  if (password.length < MIN_PASSWORD) return 1;
  return newPasswordProblem(password) ? 2 : 3;
}

/**
 * The words to show when the identity provider refuses a password as weak.
 * @param {any} data The provider's answer, which may list reasons under ``weak_password.reasons``.
 * @returns {string} The message.
 */
export function weakPasswordMessage(data) {
  const reasons = (data && data.weak_password && data.weak_password.reasons) || [];
  if (reasons.includes("pwned")) return "This password has appeared in a data breach. Choose a different one.";
  return `Choose a stronger password. ${PASSWORD_HINT}`;
}

/**
 * Check a new password typed twice.
 * @param {string} password The new password.
 * @param {string} repeat The same password typed again.
 * @returns {string} What is wrong, or "" when it can be sent.
 */
export function passwordProblem(password, repeat) {
  const problem = newPasswordProblem(password);
  if (problem) return problem;
  if (password !== repeat) return "The two passwords don't match.";
  return "";
}

/**
 * How a password field and its eye button look when the password is shown or hidden.
 * @param {boolean} show Whether the password is shown.
 * @returns {{type: string, pressed: string, label: string}} The field type and the button's state and label.
 */
export function eyeState(show) {
  return show
    ? { type: "text", pressed: "true", label: "Hide password" }
    : { type: "password", pressed: "false", label: "Show password" };
}

/**
 * Check a password change: the current password, then the new one typed twice.
 * @param {string} current The current password.
 * @param {string} password The new password.
 * @param {string} repeat The same new password typed again.
 * @returns {string} What is wrong, or "" when it can be sent.
 */
export function changeProblem(current, password, repeat) {
  if (!current) return "Enter your current password.";
  return passwordProblem(password, repeat);
}

/**
 * The words to show when the identity provider refuses a password change.
 * @param {string} code The provider's error code, or "" when there is none.
 * @param {any} [data] The provider's answer, read for the reasons a password is weak.
 * @returns {string} The message.
 */
export function passwordRefusal(code, data) {
  switch (code) {
    case "same_password":
      return "Choose a password different from your current one.";
    case "weak_password":
      return weakPasswordMessage(data);
    case "reauthentication_needed":
      return "For your security, sign out and sign in again, then change your password.";
    case "current_password_invalid":
    case "current_password_mismatch":
    case "invalid_credentials":
      return "Your current password isn't right.";
    case "current_password_required":
      return "Enter your current password.";
    default:
      return "Your password couldn't be changed right now. Please try again.";
  }
}
