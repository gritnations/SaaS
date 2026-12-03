// The rules behind the team screens: what staff may open, how the owner's switches are worded, and how an invitation
// link's secret is read. Pure: no page, no network. The server decides what staff may do; this only keeps the screens
// from offering what the server would refuse.

/**
 * The screens a staff member may open. Everything else, including Payments, Page design, Settings and Plan, is the
 * owner's. Your account opens for staff with only their own details.
 */
export const STAFF_PAGES = ["today", "bookings", "services", "hours", "account"];

/** The staff switches, in the order the owner sees them. The keys are the API's. */
export const SWITCHES = [
  { key: "add_bookings", label: "Add and move bookings", note: "For customers who phone or walk in." },
  { key: "cancel_refund", label: "Cancel bookings and refund", note: "A booking paid online is refunded in full." },
  { key: "request_payment", label: "Ask customers to pay online", note: "When adding a booking." },
  { key: "manage_days_off", label: "Manage days off", note: "Close days, or open them again." },
];

/** What a secret in an invitation link looks like: letters, digits, "-" and "_", as the server makes them. */
const SECRET = /^[A-Za-z0-9_-]{20,200}$/;

/**
 * Whether a staff member may open a screen.
 * @param {string} current The key a page passes to mark itself current.
 * @returns {boolean} True for the four staff screens.
 */
export function staffMayOpen(current) {
  return STAFF_PAGES.includes(current);
}

/**
 * Pick the menu items a person may see.
 * @param {string} role "owner" or "staff".
 * @param {Array<[string, string, string]>} menu All items as [key, label, address].
 * @returns {Array<[string, string, string]>} The items for that role.
 */
export function menuFor(role, menu) {
  return role === "staff" ? menu.filter(([key]) => STAFF_PAGES.includes(key)) : menu.filter(([key]) => key !== "more");
}

/**
 * Sort the items a person may see into the menu's groups, in the groups' order.
 * A group left with no items for this person is dropped, so staff never see an empty heading.
 * @param {string} role "owner" or "staff".
 * @param {Array<[string, string, string]>} menu All items as [key, label, address].
 * @param {Array<{title: string, keys: string[]}>} groups The groups; an empty title means no heading.
 * @returns {Array<{title: string, items: Array<[string, string, string]>}>} The groups this person sees.
 */
export function groupMenu(role, menu, groups) {
  const allowed = menuFor(role, menu);
  return groups
    .map(({ title, keys }) => ({
      title,
      items: keys.map((key) => allowed.find(([k]) => k === key)).filter(Boolean),
    }))
    .filter((group) => group.items.length > 0);
}

/**
 * Read an invitation secret from the part of a web address after "#".
 * @param {string} hashText The address's hash, with or without the "#".
 * @returns {string} The secret, or "" when it does not look like one.
 */
export function secretFrom(hashText) {
  const text = String(hashText || "").replace(/^#/, "");
  return SECRET.test(text) ? text : "";
}

/**
 * Describe where an invitation stands, for the owner.
 * @param {{expired: boolean, expires_at: string, email_sent?: boolean|null}} invitation The invitation.
 * @param {Intl.DateTimeFormat} formatter Writes the date the link works until.
 * @returns {string} A short sentence.
 */
export function invitationStatus(invitation, formatter) {
  if (invitation.expired) return "The link has expired. Send it again.";
  return `Waiting for them to accept. The link works until ${formatter.format(new Date(invitation.expires_at))}.`;
}
