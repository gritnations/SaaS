// The Customers screen: what the server's list reads as. No page access here, so it can be tested.

const REFERENCE = /^[A-Z0-9]{10}$/;

/**
 * Whether a value is absent or a moment in time.
 * @param {unknown} value The value from the server.
 * @returns {boolean} True for null and for a date and time that can be read.
 */
function isMoment(value) {
  return value === null || (typeof value === "string" && !Number.isNaN(Date.parse(value)));
}

/**
 * Read one customer from the server.
 * @param {any} item The customer as sent.
 * @returns {{reference: string, name: string, email: string, phone: string | null, bookings: number,
 *   last: string | null, next: string | null} | null} The customer, or null when anything is missing or wrong.
 */
function readCustomer(item) {
  const right =
    typeof item?.reference === "string" &&
    REFERENCE.test(item.reference) &&
    typeof item.name === "string" &&
    typeof item.email === "string" &&
    (item.phone === null || typeof item.phone === "string") &&
    Number.isInteger(item.bookings) &&
    item.bookings >= 0 &&
    isMoment(item.last_appointment) &&
    isMoment(item.next_appointment);
  if (!right) return null;
  return {
    reference: item.reference,
    name: item.name,
    email: item.email,
    phone: item.phone,
    bookings: item.bookings,
    last: item.last_appointment,
    next: item.next_appointment,
  };
}

/**
 * Read the server's list. Anything missing or wrong means nothing is shown, so that a broken answer never
 * appears as a business with no customers.
 * @param {unknown} data The answer from the server.
 * @returns {{customers: NonNullable<ReturnType<typeof readCustomer>>[], more: boolean} | null} The list, or null.
 */
export function customerList(data) {
  if (!Array.isArray(data?.customers) || typeof data.more !== "boolean") return null;
  const customers = data.customers.map(readCustomer);
  if (customers.includes(null)) return null;
  return { customers, more: data.more };
}

/**
 * Read one customer's page. Appointments still to happen are listed soonest first; the rest keep the server's order,
 * latest first. Anything missing or wrong means nothing is shown.
 * @param {unknown} data The answer from the server.
 * @param {number} now The present, in milliseconds.
 * @returns {{customer: NonNullable<ReturnType<typeof readCustomer>>, currency: string, coming: any[],
 *   earlier: any[], more: boolean} | null} The page, or null.
 */
export function customerHistory(data, now) {
  const customer = readCustomer(data?.customer);
  if (!customer || typeof data.currency !== "string" || typeof data.more !== "boolean") return null;
  const right = (b) =>
    typeof b?.reference === "string" &&
    REFERENCE.test(b.reference) &&
    (b.status === "confirmed" || b.status === "cancelled") &&
    typeof b.service_name === "string" &&
    typeof b.label === "string" &&
    typeof b.date === "string" &&
    /^\d{4}-\d{2}-\d{2}$/.test(b.date) &&
    typeof b.ends_at === "string" &&
    !Number.isNaN(Date.parse(b.ends_at)) &&
    Number.isInteger(b.price_minor) &&
    typeof b.payment_status === "string";
  if (!Array.isArray(data.bookings) || !data.bookings.every(right)) return null;
  const isComing = (b) => b.status === "confirmed" && Date.parse(b.ends_at) > now;
  return {
    customer,
    currency: data.currency,
    coming: data.bookings.filter(isComing).reverse(),
    earlier: data.bookings.filter((b) => !isComing(b)),
    more: data.more,
  };
}

/**
 * A booking's date as people read it.
 * @param {string} day The local date, as "2026-12-08".
 * @returns {string} For example "Tue, 8 Dec 2026".
 */
export function bookingDay(day) {
  const style = { weekday: "short", day: "numeric", month: "short", year: "numeric", timeZone: "UTC" };
  return new Intl.DateTimeFormat("en-GB", style).format(new Date(`${day}T00:00:00Z`));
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

/**
 * What to tell the owner after a booking was added for a customer.
 * @param {string} reference The new booking's reference.
 * @param {boolean} link Whether the customer was sent a payment link.
 * @param {boolean} refreshed Whether the page could reload the customer afterwards.
 * @returns {string} The message. It always says the booking was added, even when the page could not refresh.
 */
export function addedMessage(reference, link, refreshed) {
  const sent = link ? "The customer has been emailed a payment link." : "The customer has been emailed.";
  return refreshed
    ? `Added ${reference}. ${sent}`
    : `Added ${reference}. ${sent} The page could not refresh, so reload it to see the booking.`;
}
