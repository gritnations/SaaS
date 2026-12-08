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
 * Read counts by weekday or by hour of the day.
 * @param {unknown} list The list from the server.
 * @param {string} key "weekday" or "hour".
 * @param {number} size How many values the key can take, counted from 0.
 * @returns {{at: number, open: boolean, bookings: number}[] | null} The counts, or null if anything is wrong.
 */
function counts(list, key, size) {
  if (!Array.isArray(list)) return null;
  const right = (item) =>
    Number.isInteger(item?.[key]) &&
    item[key] >= 0 &&
    item[key] < size &&
    typeof item.open === "boolean" &&
    Number.isInteger(item.bookings) &&
    item.bookings >= 0;
  if (!list.every(right) || new Set(list.map((item) => item[key])).size !== list.length) return null;
  return list.map((item) => ({ at: item[key], open: item.open, bookings: item.bookings }));
}

/**
 * Read the server's figures. Anything missing or wrong means nothing is shown, so that a broken answer never
 * appears as zeros.
 * @param {unknown} data The answer from the server.
 * @returns {{weeks: number, firstDay: string, lastDay: string, bookings: number, bookingsPrevious: number,
 *   cancelled: number, paidOnline: number, payAtVenue: number, returning: number,
 *   topServices: {name: string, bookings: number}[], days: {at: number, open: boolean, bookings: number}[],
 *   hours: {at: number, open: boolean, bookings: number}[]} | null} The figures, or null.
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
  const days = counts(data.by_weekday, "weekday", 7);
  const hours = counts(data.by_hour, "hour", 24);
  if (days?.length !== 7 || !hours) return null;
  figures.days = days;
  figures.hours = hours;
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

const WEEKDAYS = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"];

/**
 * An hour of the day on the 12-hour clock.
 * @param {number} hour 0 to 24.
 * @returns {string} For example "10 am" or "12 pm", with a space that does not break across lines.
 */
function hourName(hour) {
  return `${hour % 12 || 12}\u00a0${hour % 24 < 12 ? "am" : "pm"}`;
}

/**
 * The hour that starts at a time, written short, so that several fit on a phone.
 * @param {number} hour 0 to 23.
 * @returns {string} For example "10–11 am" or "11 am–12 pm".
 */
function hourRange(hour) {
  const sameHalf = hour % 12 !== 11;
  return `${sameHalf ? hour % 12 || 12 : hourName(hour)}–${hourName(hour + 1)}`;
}

/**
 * Name the entries that share one count, at most two of them by name.
 * @param {string[]} names Their names, in order.
 * @param {number} bookings The count each of them has.
 * @returns {string} For example "Monday and 2 more · 3 bookings each".
 */
function shared(names, bookings) {
  const listed = names.length > 2 ? `${names[0]}, ${names[1]} and ${names.length - 2} more` : names.join(" and ");
  return `${listed} · ${bookings} ${bookings === 1 ? "booking" : "bookings"}${names.length > 1 ? " each" : ""}`;
}

/**
 * The busiest and quietest of a set of counts. The busiest is taken from all of them, the quietest only from
 * those the business is open for.
 * @param {{at: number, open: boolean, bookings: number}[]} list The counts, in the order to name them.
 * @param {(at: number) => string} name What to call one.
 * @param {string} noun "day" or "time".
 * @returns {[string, string]} The busiest and the quietest, in words.
 */
function extremes(list, name, noun) {
  const pick = (bookings, from) =>
    shared(
      from.filter((item) => item.bookings === bookings).map((item) => name(item.at)),
      bookings,
    );
  const most = Math.max(...list.map((item) => item.bookings));
  const open = list.filter((item) => item.open);
  const least = Math.min(...open.map((item) => item.bookings));
  let quietest = "–";
  if (open.length) quietest = least === most ? `No quieter ${noun}` : pick(least, open);
  return [pick(most, list), quietest];
}

/**
 * The busy times panel's rows.
 * @param {{at: number, open: boolean, bookings: number}[]} days The seven weekdays.
 * @param {{at: number, open: boolean, bookings: number}[]} hours The hours that are open or had a booking.
 * @returns {[string, string][]} Label and value for each row, or nothing when the period had no bookings.
 */
export function busyRows(days, hours) {
  if (!days.some((day) => day.bookings)) return [];
  // Weeks read Monday first.
  const week = [...days].sort((a, b) => ((a.at + 6) % 7) - ((b.at + 6) % 7));
  const [busyDay, quietDay] = extremes(week, (at) => WEEKDAYS[at], "day");
  const clockOrder = [...hours].sort((a, b) => a.at - b.at);
  const [busyHour, quietHour] = extremes(clockOrder, hourRange, "time");
  return [
    ["Busiest day", busyDay],
    ["Quietest day", quietDay],
    ["Busiest time", busyHour],
    ["Quietest time", quietHour],
  ];
}
