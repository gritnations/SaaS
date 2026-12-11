// Owner Today screen: set-up checklist, upcoming and cancelled bookings, the booking link and this week's figures.
// All text reaches the page through textContent.

import { mayAddBookings } from "./add-booking.js";
import { limitBanner } from "./email-limit.js";
import { addDays, clock, dateParts, el, fill, money, today } from "./gn.js";
import { bookingChip, bookingLink, notice, owner, publicBusiness, startOwnerPage } from "./owner.js";
import { hoursDone, servicesDone } from "./setup-model.js";
import { saveSetup } from "./setup-save.js";
import { comparison, weekFigures } from "./week-model.js";

const input = (id) => document.getElementById(id);
let tab = "upcoming";
const data = { slug: "", name: "", currency: "GBP", zone: "Europe/London", bookings: [], staff: false };

/**
 * Format an amount, showing a zero total as a zero amount rather than "Free".
 * @param {number} minor Amount in minor units.
 * @returns {string} The amount.
 */
function total(minor) {
  if (minor) return money(minor, data.currency);
  return new Intl.NumberFormat("en-GB", {
    style: "currency",
    currency: data.currency,
    maximumFractionDigits: 0,
  }).format(0);
}

/** Fill the greeting, date and booking page link. */
function showHeader() {
  const hour = Number(
    new Intl.DateTimeFormat("en-GB", { timeZone: data.zone, hour: "2-digit", hourCycle: "h23" }).format(new Date()),
  );
  input("head-title").textContent = hour < 12 ? "Good morning" : hour < 18 ? "Good afternoon" : "Good evening";
  input("head-sub").textContent = `${dateParts(today(data.zone)).long} · ${data.name}`;
  input("open-page").href = bookingLink(data.slug);
  document.title = `Today · ${data.name}`;
}

/** The answers the set-up box was last drawn from, or null before the first drawing. */
let setupParts = null;

/** Changes made before the checklist loaded, so that the loaded answer does not undo them. */
const pending = {};

/**
 * Build the set-up checklist.
 * @param {{services: any, hours: any, payments: any, setup: any}} parts The owner answers, or null where they
 *   failed.
 */
function showSetup(parts) {
  setupParts = parts;
  const saved = parts.setup || {};
  const steps = [
    {
      name: "Check your services",
      note: "Names, length and price",
      done: servicesDone(parts.services, Boolean(saved.services_checked)),
      href: "/app/services/",
    },
    {
      name: "Check your opening hours",
      note: "The days and times you take bookings",
      done: hoursDone(parts.hours, Boolean(saved.hours_checked)),
      href: "/app/hours/",
    },
    {
      name: "Share your link",
      note: "Copy it or send it to customers",
      done: Boolean(saved.link_shared),
      href: "#share",
    },
    {
      name: "Take card payments (optional)",
      note: "Connect Stripe for online payments",
      done: Boolean(parts.payments && parts.payments.connected && parts.payments.enabled),
      href: "/app/payments/",
    },
  ];
  const doneCount = steps.filter((s) => s.done).length;
  if (doneCount === steps.length) {
    input("setup").hidden = true;
    input("setup-show").hidden = true;
    return;
  }
  input("setup-count").textContent = `${doneCount} of ${steps.length} done`;
  fill(input("setup-bar"), ...steps.map((s) => el("i", { class: s.done ? "on" : "" })));
  fill(
    input("setup-steps"),
    ...steps.map((s) =>
      el(
        "li",
        {},
        el(
          "a",
          { class: s.done ? "step is-done" : "step", href: s.href },
          el("span", { class: "st-tick", "aria-hidden": "true" }, s.done ? "✓" : ""),
          el("strong", {}, s.name),
          s.done ? el("span", { class: "visually-hidden" }, "Done") : el("span", { class: "note" }, s.note),
        ),
      ),
    ),
  );
  const hidden = Boolean(saved.hidden);
  input("setup").hidden = hidden;
  input("setup-show").hidden = !hidden;
}

/**
 * Show a set-up change at once, then save it to the business.
 * @param {object} change For example { hidden: true }.
 */
function keepSetup(change) {
  if (setupParts) showSetup({ ...setupParts, setup: { ...setupParts.setup, ...change } });
  else Object.assign(pending, change);
  saveSetup(data.slug, change).then((saved) => {
    if (!saved) notice("app-msg", "That couldn't be saved. Check your connection and try again.");
  });
}

/** Wire the buttons that put the set-up box away and bring it back. */
function wireSetup() {
  const put = (hidden, focus) => {
    keepSetup({ hidden });
    input(focus).focus();
  };
  input("setup-hide").addEventListener("click", () => put(true, "setup-show-btn"));
  input("setup-show-btn").addEventListener("click", () => put(false, "setup-hide"));
  // Coming back with the browser's Back button can show the page as it was left, so load the ticks again.
  window.addEventListener("pageshow", (event) => {
    if (event.persisted && setupParts) loadSetup();
  });
}

/** Load what the set-up box is drawn from, then draw it. */
async function loadSetup() {
  const [services, hours, payments, setup] = await Promise.all(
    ["services", "hours", "payments", "setup"].map((part) => owner(`/businesses/${data.slug}/${part}`)),
  );
  const answer = (result) => (result.status === 200 ? result.data : null);
  showSetup({
    services: answer(services),
    hours: answer(hours),
    payments: answer(payments),
    setup: { ...answer(setup), ...pending },
  });
}

/**
 * The label for a day heading.
 * @param {string} iso The date.
 * @returns {string} For example "Today · Mon 26".
 */
function dayLabel(iso) {
  const p = dateParts(iso);
  const now = today(data.zone);
  if (iso === now) return `Today · ${p.dow} ${p.day}`;
  if (iso === addDays(now, 1)) return `Tomorrow · ${p.dow} ${p.day}`;
  return `${p.dow} ${p.day} ${p.month}`;
}

/** Draw the bookings list for the current tab. */
function showBookings() {
  input("tab-upcoming").setAttribute("aria-selected", String(tab === "upcoming"));
  input("tab-cancelled").setAttribute("aria-selected", String(tab === "cancelled"));
  input("bk-h").textContent = tab === "upcoming" ? "Upcoming bookings" : "Cancelled bookings";
  const now = Date.now();
  const rows =
    tab === "upcoming"
      ? data.bookings.filter((b) => b.status !== "cancelled" && b.status !== "expired" && new Date(b.ends_at) > now)
      : data.bookings.filter((b) => b.status === "cancelled");
  if (!rows.length) {
    fill(
      input("bk-list"),
      el(
        "p",
        { class: "pad muted" },
        tab === "upcoming"
          ? "No upcoming bookings in the next two weeks. Share your link to get your first one."
          : "No cancelled bookings in these two weeks.",
      ),
    );
    return;
  }
  const parts = [];
  let current = "";
  for (const b of rows.slice(0, 20)) {
    if (b.date !== current) {
      current = b.date;
      parts.push(el("div", { class: "day-label" }, dayLabel(b.date)));
    }
    parts.push(
      el(
        "a",
        { class: "bk-row link-row", href: `/app/bookings/#${b.reference}` },
        el("span", { class: "bk-time" }, clock(b.time)),
        el("span", { class: "who" }, el("strong", {}, b.customer_name), el("span", {}, b.service_name)),
        el("span", { class: "meta" }, bookingChip(b, data.currency), el("span", { class: "ref" }, b.reference)),
      ),
    );
  }
  fill(input("bk-list"), ...parts);
}

/** Warn the owner when this month's customer emails are running out. Silent if the count can't be read. */
async function loadEmailLimit() {
  const answer = await owner(`/businesses/${data.slug}/email-usage`);
  const words = answer.status === 200 ? limitBanner(answer.data) : null;
  if (!words) return;
  input("email-limit").textContent = words;
  input("email-limit").hidden = false;
}

/** Load and fill this week's figures. The server counts them; the owner only. */
async function loadWeek() {
  const answer = await owner(`/businesses/${data.slug}/week-figures`);
  const week = answer.status === 200 ? weekFigures(answer.data) : null;
  if (!week) {
    input("wk-msg").textContent = "This week's figures couldn't load. Refresh the page to try again.";
    input("wk-msg").hidden = false;
    return;
  }
  input("st-count").textContent = String(week.bookings);
  input("st-compare").textContent = comparison(week.bookings, week.bookingsLastWeek);
  input("st-returning").textContent = String(week.returning);
  input("st-paid").textContent = total(week.paidOnline);
  input("st-venue").textContent = `${total(week.dueAtVenue)} due at the venue`;
  input("st-cancelled").textContent = String(week.cancelled);
}

/** Record that the owner has shared the link, once. */
function markShared() {
  if (!setupParts?.setup?.link_shared) keepSetup({ link_shared: true });
}

/** Wire the share card. */
function wireShare() {
  const link = bookingLink(data.slug);
  input("share-link").textContent = link.replace(/^https:\/\//, "");
  input("share-open").href = link;
  const say = (text) => {
    input("share-msg").textContent = text;
  };
  input("copy").addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(link);
      input("copy").textContent = "Copied ✓";
      say("Paste it into Instagram, Google or your website.");
      markShared();
    } catch {
      say(`Copy this link: ${link}`);
    }
  });
  input("share-btn").addEventListener("click", async () => {
    if (navigator.share) {
      try {
        await navigator.share({ title: data.name, text: `Book with ${data.name}`, url: link });
        markShared();
      } catch {
        // The owner closed the share sheet.
      }
    } else {
      input("copy").click();
    }
  });
}

/**
 * Replace the bookings list with a message and a button that loads the page again.
 * @param {string} message What went wrong.
 */
function showLoadFailure(message) {
  const retry = el("button", { type: "button", class: "btn small" }, "Retry");
  retry.addEventListener("click", () => location.reload());
  fill(input("bk-list"), el("div", { class: "pad" }, el("p", { class: "muted" }, message), retry));
}

/** Load everything and draw the page. */
async function start() {
  const page = await startOwnerPage("today");
  if (!page) {
    // The page is leaving, or the shared frame has already said why it stopped. Either way the bookings will
    // not load, so the "Loading bookings…" text must not stay on screen.
    if (input("app-msg").hidden) fill(input("bk-list"));
    else showLoadFailure("Bookings couldn't load.");
    return;
  }
  data.slug = page.slug;
  data.name = page.business.name;
  data.staff = page.role === "staff";
  input("add-link").hidden = !mayAddBookings(page);
  const pub = await publicBusiness(data.slug);
  if (pub) {
    data.currency = pub.currency || data.currency;
    data.zone = pub.time_zone || data.zone;
  }
  showHeader();
  if (data.staff) {
    // Staff see the bookings only: no set-up box, share links or money totals.
    input("setup").remove();
    input("setup-show").remove();
    document.querySelector(".col").remove();
    document.querySelector(".today-week").remove();
    document.querySelector(".grid").classList.add("staff");
  } else {
    wireShare();
    wireSetup();
  }

  const now = today(data.zone);
  const weekday = (new Date(`${now}T12:00:00Z`).getUTCDay() + 6) % 7;
  const monday = addDays(now, -weekday);
  const setupLoaded = data.staff ? Promise.resolve() : loadSetup();
  const weekLoaded = data.staff ? Promise.resolve() : loadWeek();
  const limitLoaded = data.staff ? Promise.resolve() : loadEmailLimit();
  const bookings = await owner(`/businesses/${data.slug}/bookings?start=${monday}&days=14`);
  if (bookings.status === 200 && bookings.data && Array.isArray(bookings.data.bookings)) {
    data.zone = bookings.data.time_zone || data.zone;
    data.bookings = bookings.data.bookings;
    showBookings();
  } else {
    showLoadFailure("Bookings couldn't load. Check your connection and try again.");
  }
  await Promise.all([setupLoaded, weekLoaded, limitLoaded]);
}

input("tab-upcoming").addEventListener("click", () => {
  tab = "upcoming";
  showBookings();
});
input("tab-cancelled").addEventListener("click", () => {
  tab = "cancelled";
  showBookings();
});
start();
