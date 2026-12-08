// The Insights screen: what the server's period figures read as. No page access here, so it can be tested.

/** The period lengths the server offers, in complete weeks. */
export const PERIODS = [4, 13, 52];

/** The server's counts and amounts, and the names used on the page. */
const FIELDS = {
  bookings: "bookings",
  bookings_previous: "bookingsPrevious",
  cancelled: "cancelled",
  paid_online_minor: "paidOnline",
  due_at_venue_minor: "payAtVenue",
  returning_customers: "returning",
};

const DAY = /^\d{4}-\d{2}-\d{2}$/;

/**
 * Whether a value is a day that exists, as YYYY-MM-DD.
 * @param {unknown} value The value from the server.
 * @returns {boolean} False for another shape, and for days such as 31 February or month 13.
 */
function isDay(value) {
  if (typeof value !== "string" || !DAY.test(value)) return false;
  const time = Date.parse(`${value}T12:00:00Z`);
  // An impossible day either fails to parse or rolls over into the next month.
  return !Number.isNaN(time) && new Date(time).toISOString().startsWith(value);
}

/**
 * Read the most booked services.
 * @param {unknown} list The list from the server.
 * @returns {{name: string, bookings: number}[] | null} The services, or null if the list or any entry is wrong.
 */
function topServices(list) {
  if (!Array.isArray(list)) return null;
  const right = (item) => typeof item?.name === "string" && item.name && Number.isInteger(item.bookings);
  if (!list.every((item) => right(item) && item.bookings > 0)) return null;
  return list.map((item) => ({ name: item.name, bookings: item.bookings }));
}

/**
 * Read the server's figures. Anything missing or wrong means nothing is shown, so that a broken answer never
 * appears as zeros.
 * @param {unknown} data The answer from the server.
 * @returns {{weeks: number, firstDay: string, lastDay: string, bookings: number, bookingsPrevious: number,
 *   cancelled: number, paidOnline: number, payAtVenue: number, returning: number,
 *   topServices: {name: string, bookings: number}[]} | null} The figures, or null.
 */
export function periodFigures(data) {
  if (!PERIODS.includes(data?.weeks) || !isDay(data.first_day) || !isDay(data.last_day)) return null;
  const figures = { weeks: data.weeks, firstDay: data.first_day, lastDay: data.last_day };
  for (const [field, name] of Object.entries(FIELDS)) {
    const value = data[field];
    if (!Number.isInteger(value) || value < 0) return null;
    figures[name] = value;
  }
  const services = topServices(data.top_services);
  if (!services) return null;
  figures.topServices = services;
  return figures;
}

/**
 * Say how the period's bookings compare with the period before.
 * @param {number} now Bookings in the period.
 * @param {number} before Bookings in the period before.
 * @param {number} weeks The period's length.
 * @returns {string} The comparison in words.
 */
export function periodComparison(now, before, weeks) {
  const previous = `the ${weeks} weeks before`;
  if (now === before) return `Same as ${previous}`;
  return `${Math.abs(now - before)} ${now > before ? "more" : "fewer"} than ${previous}`;
}

/**
 * The period's dates in words, with the first year only when it differs from the last.
 * @param {string} firstDay The first day, as YYYY-MM-DD.
 * @param {string} lastDay The last day, as YYYY-MM-DD.
 * @returns {string} For example "9 November to 6 December 2026".
 */
export function periodDates(firstDay, lastDay) {
  const write = (day, year) =>
    new Intl.DateTimeFormat("en-GB", {
      day: "numeric",
      month: "long",
      year: year ? "numeric" : undefined,
      timeZone: "UTC",
    }).format(new Date(`${day}T12:00:00Z`));
  return `${write(firstDay, firstDay.slice(0, 4) !== lastDay.slice(0, 4))} to ${write(lastDay, true)}`;
}
