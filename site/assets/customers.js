// Owner Customers screen: everyone who has booked, built by the server from the bookings.

import { el, fill } from "./gn.js";
import { customerCount, customerDates, customerList } from "./customers-model.js";
import { notice, owner, startOwnerPage } from "./owner.js";

const byId = (id) => document.getElementById(id);

/**
 * One customer's row.
 * @param {{name: string, email: string, phone: string | null, bookings: number, last: string | null,
 *   next: string | null}} customer The customer.
 * @param {string} timeZone The business's time zone.
 * @returns {HTMLElement} The list item.
 */
function row(customer, timeZone) {
  return el(
    "li",
    {},
    el(
      "a",
      { href: `/app/customer/#${customer.reference}` },
      el(
        "div",
        {},
        el("strong", {}, customer.name),
        el("span", {}, customer.email),
        customer.phone ? el("span", {}, customer.phone) : null,
      ),
      el("div", {}, ...customerDates(customer, timeZone).map((line) => el("span", {}, line))),
    ),
  );
}

/** Start the page. */
async function start() {
  const page = await startOwnerPage("customers");
  if (!page) return;
  document.title = `Customers · ${page.business.name}`;
  const answer = await owner(`/businesses/${page.slug}/customers`);
  const found = answer.status === 200 ? customerList(answer.data) : null;
  if (!found) {
    fill(byId("cu-list"), el("li", {}, "–"));
    notice("app-msg", "Your customers couldn't load. Reload the page to try again.");
    return;
  }
  byId("head-sub").textContent = customerCount(found.customers.length, found.more);
  const rows = found.customers.map((customer) => row(customer, page.business.time_zone));
  fill(byId("cu-list"), ...(rows.length ? rows : [el("li", { class: "muted small" }, "Nobody has booked yet.")]));
}

start();
