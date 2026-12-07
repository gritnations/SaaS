// Owner Insights screen: the last 4, 13 or 52 complete weeks against the same number before. The server counts them.

import { money } from "./gn.js";
import { PERIODS, periodComparison, periodDates, periodFigures } from "./insights-model.js";
import { notice, owner, publicBusiness, startOwnerPage } from "./owner.js";

const byId = (id) => document.getElementById(id);
const VALUES = ["in-count", "in-paid", "in-venue", "in-cancelled", "in-returning"];
let slug = "";
let currency = "GBP";
let wanted = PERIODS[0];

/**
 * Format an amount, showing a zero total as a zero amount rather than "Free".
 * @param {number} minor Amount in minor units.
 * @returns {string} The amount.
 */
function total(minor) {
  if (minor) return money(minor, currency);
  return new Intl.NumberFormat("en-GB", { style: "currency", currency, maximumFractionDigits: 0 }).format(0);
}

/**
 * Clear the figures, so that one period's numbers never sit under another's name. The two text lines keep a
 * non-breaking space, so that they keep their height and nothing on the page moves while the next period loads.
 */
function clear() {
  for (const id of VALUES) byId(id).textContent = "–";
  byId("in-compare").textContent = " ";
  byId("head-sub").textContent = " ";
}

/**
 * Load and show one period.
 * @param {number} weeks The period's length.
 */
async function load(weeks) {
  wanted = weeks;
  for (const length of PERIODS) byId(`tab-${length}`).setAttribute("aria-selected", String(length === weeks));
  clear();
  notice("app-msg", "");
  const answer = await owner(`/businesses/${slug}/period-figures?weeks=${weeks}`);
  // A slower answer for a period the owner has since left is dropped.
  if (weeks !== wanted) return;
  const found = answer.status === 200 ? periodFigures(answer.data) : null;
  if (!found || found.weeks !== weeks) {
    notice("app-msg", "These figures couldn't load. Choose the period again to retry.");
    return;
  }
  byId("head-sub").textContent = periodDates(found.firstDay, found.lastDay);
  byId("in-count").textContent = String(found.bookings);
  byId("in-compare").textContent = periodComparison(found.bookings, found.bookingsPrevious, found.weeks);
  byId("in-paid").textContent = total(found.paidOnline);
  byId("in-venue").textContent = total(found.payAtVenue);
  byId("in-cancelled").textContent = String(found.cancelled);
  byId("in-returning").textContent = String(found.returning);
}

/** Start the page. */
async function start() {
  const page = await startOwnerPage("insights");
  if (!page) return;
  slug = page.slug;
  document.title = `Insights · ${page.business.name}`;
  const pub = await publicBusiness(slug);
  if (pub) currency = pub.currency || currency;
  for (const length of PERIODS) byId(`tab-${length}`).addEventListener("click", () => load(length));
  await load(wanted);
}

start();
