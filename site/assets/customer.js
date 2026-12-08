// Owner screen for one customer: their contact details and their bookings.
// All text reaches the page through textContent.

import { addBookingForm } from "./add-booking.js";
import { el, fill } from "./gn.js";
import { bookingDay, customerDates, customerHistory } from "./customers-model.js";
import { bookingChip, notice, owner, startOwnerPage } from "./owner.js";

/** An email made only of ordinary characters. Anything else is shown as text, never as a link, because a "?" or "&" could pre-fill a message when clicked. */
const PLAIN_EMAIL = /^[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$/;
const byId = (id) => document.getElementById(id);

/**
 * The customer's email and phone, as text.
 * @param {{email: string, phone: string | null}} customer The customer.
 * @returns {Node[]} What to show.
 */
function contact(customer) {
  const email = el("span", {}, customer.email);
  return customer.phone ? [email, el("br"), el("span", {}, customer.phone)] : [email];
}

/**
 * Links to reach the customer. An email button only for a plain address, a call button only where there is a number.
 * @param {{email: string, phone: string | null}} customer The customer.
 * @returns {Node[]} The buttons.
 */
function actions(customer) {
  const button = (href, text) => el("a", { class: "btn ghost small", href }, text);
  const buttons = [];
  if (PLAIN_EMAIL.test(customer.email)) buttons.push(button(`mailto:${customer.email}`, "Email"));
  const number = (customer.phone || "").replace(/[^+0-9]/g, "");
  if (number) buttons.push(button(`tel:${number}`, "Call"));
  return buttons;
}

/**
 * Fill a list of bookings, each opening that booking on the Bookings screen.
 * @param {string} id The list's id.
 * @param {object[]} bookings The bookings.
 * @param {string} currency ISO 4217 code.
 * @param {string} none What to say when there are none.
 */
function list(id, bookings, currency, none) {
  const rows = bookings.map((b) =>
    el(
      "li",
      {},
      el(
        "a",
        { href: `/app/bookings/#${b.reference}` },
        el("div", {}, el("strong", {}, bookingDay(b.date)), el("span", {}, b.label), el("span", {}, b.service_name)),
        el("div", {}, bookingChip(b, currency)),
      ),
    ),
  );
  fill(byId(id), ...(rows.length ? rows : [el("li", { class: "muted small" }, none)]));
}

/**
 * Read this customer from the server and show them.
 * @param {{slug: string, business: {name: string, time_zone: string}}} page What the page was started with.
 * @returns {Promise<ReturnType<typeof customerHistory>>} What was shown, or null when it couldn't be.
 */
async function show(page) {
  const reference = location.hash.slice(1).toUpperCase();
  const answer = /^[A-Z0-9]{10}$/.test(reference)
    ? await owner(`/businesses/${page.slug}/customers/${reference}`)
    : { status: 404 };
  const found = answer.status === 200 ? customerHistory(answer.data, Date.now()) : null;
  if (!found) {
    notice(
      "app-msg",
      answer.status === 404
        ? "That customer couldn't be found. Choose one from All customers."
        : "This customer couldn't load. Reload the page to try again.",
    );
    return null;
  }
  document.title = `${found.customer.name} · ${page.business.name}`;
  byId("head-title").textContent = found.customer.name;
  byId("head-sub").textContent = customerDates(found.customer, page.business.time_zone).join(" · ");
  fill(byId("cu-contact"), ...contact(found.customer));
  list("cu-coming", found.coming, found.currency, "Nothing coming up.");
  list("cu-earlier", found.earlier, found.currency, "Nothing yet.");
  byId("cu-more").hidden = !found.more;
  byId("cu-page").hidden = false;
  return found;
}

/**
 * The button that opens the add booking form with this customer filled in. Nothing about them goes in the address.
 * @param {{slug: string, business: {name: string, time_zone: string}}} page What the page was started with.
 * @param {NonNullable<ReturnType<typeof customerHistory>>} found The customer's page.
 * @returns {HTMLElement} The button.
 */
function bookAgain(page, found) {
  const panel = byId("add-panel");
  const button = el("button", { type: "button", class: "btn small" }, "Book again");
  const close = () => {
    panel.querySelector("form")?.remove();
    panel.hidden = true;
    button.hidden = false;
  };
  button.addEventListener("click", () => {
    notice("app-msg", "");
    panel.append(
      addBookingForm({
        slug: page.slug,
        currency: found.currency,
        zone: page.business.time_zone,
        customer: found.customer,
        onClose: () => {
          close();
          button.focus();
        },
        onDone: async (reference, link) => {
          close();
          if (!(await show(page))) return;
          notice(
            "app-msg",
            link
              ? `Added ${reference}. The customer has been emailed a payment link.`
              : `Added ${reference}. The customer has been emailed.`,
            true,
          );
          byId("app-msg").scrollIntoView({ block: "nearest" });
        },
      }),
    );
    panel.hidden = false;
    button.hidden = true;
    byId("add-service").focus();
  });
  return button;
}

/** Start the page. */
async function start() {
  const page = await startOwnerPage("customers");
  if (!page) return;
  const found = await show(page);
  if (found) fill(byId("cu-actions"), bookAgain(page, found), ...actions(found.customer));
}

start();
