// The Customers screen: what the server's list reads as. No page access here, so it can be tested.

/**
 * Whether a value is absent or a moment in time.
 * @param {unknown} value The value from the server.
 * @returns {boolean} True for null and for a date and time that can be read.
 */
function isMoment(value) {
  return value === null || (typeof value === "string" && !Number.isNaN(Date.parse(value)));
}

/**
 * Read the server's list. Anything missing or wrong means nothing is shown, so that a broken answer never
 * appears as a business with no customers.
 * @param {unknown} data The answer from the server.
 * @returns {{customers: {name: string, email: string, phone: string | null, bookings: number,
 *   last: string | null, next: string | null}[], more: boolean} | null} The list, or null.
 */
export function customerList(data) {
  if (!Array.isArray(data?.customers) || typeof data.more !== "boolean") return null;
  const right = (item) =>
    typeof item?.name === "string" &&
    typeof item.email === "string" &&
    (item.phone === null || typeof item.phone === "string") &&
    Number.isInteger(item.bookings) &&
    item.bookings >= 0 &&
    isMoment(item.last_appointment) &&
    isMoment(item.next_appointment);
  if (!data.customers.every(right)) return null;
  const customers = data.customers.map((item) => ({
    name: item.name,
    email: item.email,
    phone: item.phone,
    bookings: item.bookings,
    last: item.last_appointment,
    next: item.next_appointment,
  }));
  return { customers, more: data.more };
}

/**
 * Say what a customer's bookings amount to.
 * @param {{bookings: number, last: string | null, next: string | null}} customer The customer.
 * @param {string} timeZone The business's time zone, which decides each date.
 * @returns {string[]} The count, then the last and next appointment dates where there are any.
 */
export function customerDates(customer, timeZone) {
  if (!customer.bookings) return ["No confirmed bookings"];
  const date = (moment) =>
    new Intl.DateTimeFormat("en-GB", { day: "numeric", month: "short", year: "numeric", timeZone }).format(
      new Date(moment),
    );
  const lines = [`${customer.bookings} ${customer.bookings === 1 ? "booking" : "bookings"}`];
  if (customer.last) lines.push(`Last: ${date(customer.last)}`);
  if (customer.next) lines.push(`Next: ${date(customer.next)}`);
  return lines;
}

/**
 * The line under the page's name.
 * @param {number} listed How many customers are listed.
 * @param {boolean} more Whether there are others.
 * @returns {string} For example "12 customers".
 */
export function customerCount(listed, more) {
  if (more) return `The ${listed} with the latest appointment dates`;
  return `${listed} ${listed === 1 ? "customer" : "customers"}`;
}
