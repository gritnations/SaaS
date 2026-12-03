// The rules behind the Your account screen. Pure: no page, no network. The identity provider decides whether a
// password is accepted, and the server decides who may change the business; this only keeps the screen from offering
// what they would refuse.

/**
 * Which parts of the Your account screen a person sees. Staff see only their own details; the business details are
 * the owner's, and the server refuses staff the settings route as well.
 * @param {string} role "owner" or "staff".
 * @returns {{you: boolean, business: boolean}} The parts to show.
 */
export function accountParts(role) {
  return { you: true, business: role === "owner" };
}

/** The shortest password the sign-up and reset pages accept. */
export const MIN_PASSWORD = 8;

/**
 * Check a new password typed twice.
 * @param {string} password The new password.
 * @param {string} repeat The same password typed again.
 * @returns {string} What is wrong, or "" when it can be sent.
 */
export function passwordProblem(password, repeat) {
  if (password.length < MIN_PASSWORD) return `Your password needs at least ${MIN_PASSWORD} characters.`;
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
