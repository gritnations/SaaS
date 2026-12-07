// The Today screen's "This week" card: what the server's figures read as. No page access here, so it can be tested.

/** The server's field names, and the names used on the page. */
const FIELDS = {
  bookings: "bookings",
  bookings_last_week: "bookingsLastWeek",
  cancelled: "cancelled",
  paid_online_minor: "paidOnline",
  due_at_venue_minor: "dueAtVenue",
  returning_customers: "returning",
};

/**
 * Read the server's figures. Anything missing or not a whole number of zero or more means nothing is shown,
 * so that a broken answer never appears as zeros.
 * @param {unknown} data The answer from the server.
 * @returns {{bookings: number, bookingsLastWeek: number, cancelled: number, paidOnline: number,
 *   dueAtVenue: number, returning: number} | null} The figures, or null.
 */
export function weekFigures(data) {
  const figures = {};
  for (const [field, name] of Object.entries(FIELDS)) {
    const value = data?.[field];
    if (!Number.isInteger(value) || value < 0) return null;
    figures[name] = value;
  }
  return figures;
}

/**
 * Say how this week's bookings compare with last week's.
 * @param {number} now Bookings this week.
 * @param {number} before Bookings last week.
 * @returns {string} The comparison in words.
 */
export function comparison(now, before) {
  if (now === before) return "Same as last week";
  return `${Math.abs(now - before)} ${now > before ? "more" : "fewer"} than last week`;
}

/**
 * Say how many of this week's customers have been before.
 * @param {number} count Returning customers.
 * @returns {string} The line for the card.
 */
export function returningLine(count) {
  if (count === 0) return "No returning customers yet";
  return `${count} returning ${count === 1 ? "customer" : "customers"}`;
}
