// Adding a booking for a customer (a phone or walk-in booking) and moving one, for the owner and for staff allowed
// to. The API applies opening hours, breaks, days off and other bookings; the notice period and booking window do not
// apply. A paid booking is paid at the venue, or through a payment link emailed to the customer when the API says this
// person may send one. All text reaches the page through textContent.

import { addDays, dateParts, el, fill, money, today } from "./gn.js";
import { owner } from "./owner.js";

/** How far ahead the date box lets the business choose, matching the API's limit. */
const DAYS_AHEAD = 365;

/**
 * Whether this person may add and move bookings.
 * @param {{role: string, permissions: object|null}} page What the page was started with.
 * @returns {boolean} True for the owner, and for staff with the "Add bookings" switch on.
 */
export function mayAddBookings(page) {
  return page.role !== "staff" || Boolean(page.permissions && page.permissions.add_bookings);
}

/**
 * The reason the API gave, or a general one.
 * @param {{data: any}} result The answer.
 * @param {string} fallback What to say when the API gave no reason.
 * @returns {string} The message.
 */
function reason(result, fallback) {
  return result.data && typeof result.data.detail === "string" ? result.data.detail : fallback;
}

/**
 * Fill a time list with the open sessions of one service on one day.
 * @param {HTMLSelectElement} select The list.
 * @param {string} slug The business.
 * @param {string} service The service.
 * @param {string} day The local date.
 * @param {string} [skip] A start time not to offer, such as the booking's own.
 * @returns {Promise<string[]>} How a paid booking this person adds may be paid: "venue", "online" (a payment link).
 */
async function loadTimes(select, slug, service, day, skip = "") {
  select.disabled = true;
  fill(select, el("option", { value: "" }, "Loading times…"));
  const result = await owner(
    `/businesses/${slug}/open-times?service=${encodeURIComponent(service)}&start=${day}&days=1`,
  );
  if (result.status !== 200 || !result.data || !Array.isArray(result.data.days)) {
    fill(select, el("option", { value: "" }, "Times couldn't load"));
    return [];
  }
  const pay = Array.isArray(result.data.pay_options) ? result.data.pay_options : [];
  const slots = result.data.days
    .filter((d) => d.date === day)
    .flatMap((d) => d.slots)
    .filter((s) => s.available && s.time !== skip);
  if (!slots.length) {
    fill(select, el("option", { value: "" }, "No open times this day"));
    return pay;
  }
  fill(
    select,
    el("option", { value: "" }, "Choose a time"),
    ...slots.map((s) => el("option", { value: s.time }, s.label)),
  );
  select.disabled = false;
  return pay;
}

/**
 * A labelled field.
 * @param {string} label The label.
 * @param {HTMLElement} control The input.
 * @returns {HTMLElement} The field.
 */
function field(label, control) {
  return el("label", { class: "field", for: control.id }, label, control);
}

/**
 * The form for adding a booking.
 * @param {{slug: string, currency: string, zone: string, onDone: (reference: string, link: boolean) => void,
 *   onClose: () => void, customer?: {name: string, email: string, phone: string | null}}} options The business, what to
 *   do after adding (told whether a payment link was sent) or closing, and a customer to fill in when booking again.
 * @returns {HTMLElement} The form.
 */
export function addBookingForm({ slug, currency, zone, onDone, onClose, customer }) {
  const first = today(zone);
  const service = el("select", { id: "add-service", required: true });
  const day = el("input", {
    id: "add-date",
    type: "date",
    required: true,
    min: first,
    max: addDays(first, DAYS_AHEAD),
  });
  day.value = first;
  const time = el("select", { id: "add-time", required: true, disabled: true });
  const name = el("input", { id: "add-name", type: "text", maxlength: "100", autocomplete: "off", required: true });
  const email = el("input", { id: "add-email", type: "email", maxlength: "254", autocomplete: "off", required: true });
  const phone = el("input", { id: "add-phone", type: "tel", maxlength: "32", autocomplete: "off" });
  const note = el("textarea", { id: "add-note", maxlength: "1000" });
  if (customer) {
    name.value = customer.name;
    email.value = customer.email;
    phone.value = customer.phone || "";
  }
  const price = el("p", { class: "small muted", id: "add-price" });
  const venue = el("input", { id: "add-pay-venue", type: "radio", name: "add-pay", value: "venue" });
  const online = el("input", { id: "add-pay-online", type: "radio", name: "add-pay", value: "online" });
  const choice = el(
    "fieldset",
    { class: "add-pay", hidden: true },
    el("legend", { class: "small" }, "How will the customer pay?"),
    el("label", { class: "check-row compact", for: venue.id }, venue, "At the venue"),
    el("label", { class: "check-row compact", for: online.id }, online, "Send a payment link"),
    el(
      "p",
      { class: "small muted" },
      "A payment link is emailed to the customer. The time is held for 24 hours, or until the appointment if sooner. " +
        "Once they pay, they get the usual confirmation.",
    ),
  );
  const message = el("p", { class: "small", role: "status" });
  const save = el("button", { type: "submit", class: "btn small" }, "Add booking");
  const close = el("button", { type: "button", class: "btn ghost small" }, "Close");
  const services = [];

  const chosen = () => services.find((s) => s.slug === service.value);
  /** Show how a paid service can be paid, from what the API allows this person. */
  const showPay = (offered, pay) => {
    const both = Boolean(offered && offered.price_minor) && pay.includes("online");
    choice.hidden = !both;
    venue.parentElement.hidden = !pay.includes("venue");
    if (both && !venue.checked && !online.checked) (pay.includes("venue") ? venue : online).checked = true;
    if (!offered) price.textContent = "";
    else if (!offered.price_minor) price.textContent = "Free.";
    else
      price.textContent = both
        ? `${money(offered.price_minor, currency)}.`
        : `${money(offered.price_minor, currency)}, paid at the venue.`;
  };
  const refreshTimes = async () => {
    const offered = chosen();
    showPay(offered, []);
    if (offered && day.value) showPay(offered, await loadTimes(time, slug, offered.slug, day.value));
  };
  service.addEventListener("change", refreshTimes);
  day.addEventListener("change", refreshTimes);
  close.addEventListener("click", onClose);

  const form = el(
    "form",
    { class: "add-form", novalidate: true },
    el(
      "p",
      { class: "small muted" },
      customer
        ? "Their details are filled in. They get the usual confirmation email."
        : "For a phone or walk-in booking. The customer gets the usual confirmation email.",
    ),
    el("div", { class: "add-grid" }, field("Service", service), field("Date", day), field("Time", time)),
    price,
    choice,
    el(
      "div",
      { class: "add-grid" },
      field("Customer name", name),
      field("Customer email", email),
      field("Phone (optional)", phone),
    ),
    field("Note (optional)", note),
    el("div", { class: "row" }, save, close),
    message,
  );

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const offered = chosen();
    if (!offered || !time.value || !name.value.trim() || !email.value.trim()) {
      message.textContent = "Choose a service and time, and give the customer's name and email.";
      return;
    }
    const body = {
      service: offered.slug,
      date: day.value,
      time: time.value,
      name: name.value.trim(),
      email: email.value.trim(),
    };
    if (phone.value.trim()) body.phone = phone.value.trim();
    if (note.value.trim()) body.note = note.value.trim();
    const link = Boolean(offered.price_minor) && !choice.hidden && online.checked;
    if (offered.price_minor) body.pay = link ? "online" : "venue";
    // The button stays locked until the answer arrives, so a double click cannot send it twice. Even if it did, the
    // database refuses a second booking at the same time.
    save.disabled = true;
    save.textContent = "Adding…";
    message.textContent = "";
    const result = await owner(`/businesses/${slug}/bookings`, { method: "POST", body });
    save.disabled = false;
    save.textContent = "Add booking";
    if (result.status === 201 && result.data) {
      form.reset();
      day.value = first;
      await refreshTimes();
      onDone(result.data.reference, link);
      return;
    }
    message.textContent = reason(result, "The booking couldn't be added right now. Please try again.");
    if (result.status === 409) await refreshTimes();
  });

  (async () => {
    fill(service, el("option", { value: "" }, "Loading services…"));
    const result = await owner(`/businesses/${slug}/services`);
    if (result.status !== 200 || !Array.isArray(result.data)) {
      fill(service, el("option", { value: "" }, "Services couldn't load"));
      return;
    }
    services.push(...result.data.filter((s) => s.active));
    if (!services.length) {
      fill(service, el("option", { value: "" }, "No services to book"));
      return;
    }
    fill(
      service,
      ...(services.length > 1 ? [el("option", { value: "" }, "Choose a service")] : []),
      ...services.map((s) => el("option", { value: s.slug }, s.name)),
    );
    await refreshTimes();
  })();
  return form;
}

/**
 * The step for moving one booking, under its details.
 * @param {object} b The booking.
 * @param {{slug: string, zone: string, onDone: (reference: string) => void}} options The business, and what to do
 *   after the move.
 * @returns {HTMLElement[]} The button that opens the step, and the step.
 */
export function moveStep(b, { slug, zone, onDone }) {
  const first = today(zone);
  const start = el("button", { type: "button", class: "chip-btn" }, "Move this booking");
  const day = el("input", {
    id: `move-date-${b.reference}`,
    type: "date",
    required: true,
    min: first,
    max: addDays(first, DAYS_AHEAD),
  });
  day.value = b.date;
  const time = el("select", { id: `move-time-${b.reference}`, required: true, disabled: true });
  const confirm = el("button", { type: "button", class: "btn small" }, "Move it");
  const keep = el("button", { type: "button", class: "btn ghost small" }, "Keep it");
  const message = el("p", { class: "small", role: "status" });
  const refresh = () => loadTimes(time, slug, b.service, day.value, day.value === b.date ? b.time : "");
  const step = el(
    "div",
    { class: "confirm", hidden: true },
    el("p", { class: "small" }, `Move ${b.customer_name}'s booking. They'll get an email with the new time.`),
    el("div", { class: "add-grid" }, field("New date", day), field("New time", time)),
    el("div", { class: "row" }, confirm, keep),
    message,
  );
  day.addEventListener("change", refresh);
  start.addEventListener("click", () => {
    step.hidden = false;
    start.hidden = true;
    refresh();
  });
  keep.addEventListener("click", () => {
    step.hidden = true;
    start.hidden = false;
    message.textContent = "";
  });
  confirm.addEventListener("click", async () => {
    if (!time.value) {
      message.textContent = "Choose a new time.";
      return;
    }
    confirm.disabled = true;
    confirm.textContent = "Moving…";
    const result = await owner(`/businesses/${slug}/bookings/${b.reference}/move`, {
      method: "POST",
      body: { date: day.value, time: time.value },
    });
    confirm.disabled = false;
    confirm.textContent = "Move it";
    if (result.status === 200) {
      const when = dateParts(day.value);
      onDone(`Moved ${b.reference} to ${when.long}. The customer has been emailed.`);
      return;
    }
    message.textContent = reason(result, "The booking couldn't be moved right now. Please try again.");
    if (result.status === 409) await refresh();
  });
  return [start, step];
}
