// Shared parts of the owner screens: the signed-in session, calls to the owner API, and the page frame
// (grouped sidebar, phone menu and account links). All text reaches the page through textContent.

import { auth } from "./auth.js";
import { API_URL, BOOKING_URL } from "./config.js";
import { el, fill, money } from "./gn.js";
import { icon } from "./icons.js";
import { groupMenu, menuFor, staffMayOpen } from "./team-model.js";

const SESSION_KEY = "gn_owner_session";
const PLAN_NAMES = { free: "Free", starter: "Starter", pro: "Pro" };
const TRIAL_DAYS = 14;

/** The owner menu: label, address and the key a page passes to mark itself current. */
const MENU = [
  ["today", "Today", "/app/"],
  ["bookings", "Bookings", "/app/bookings/"],
  ["customers", "Customers", "/app/customers/"],
  ["services", "Services", "/app/services/"],
  ["hours", "Opening hours", "/app/hours/"],
  ["payments", "Payments", "/app/payments/"],
  ["look", "Page design", "/app/look/"],
  ["insights", "Insights", "/app/insights/"],
  ["team", "Team", "/app/team/"],
  ["settings", "Settings", "/app/settings/"],
];

/** The sidebar's groups, in order: the everyday screens first, then those set up once. */
const MENU_GROUPS = [
  { title: "Daily", keys: ["today", "bookings", "customers"] },
  { title: "Your business", keys: ["services", "hours", "look", "payments"] },
  { title: "Manage", keys: ["insights", "team", "settings"] },
];

/** The shorter phone menu. The last tab, More, opens a page listing the screens that do not fit. */
const PHONE_MENU = ["today", "bookings", "services", "settings"];

/** The pages the More tab stands for: it shows as current on each of them. */
const MORE_PAGES = ["more", "customers", "hours", "payments", "look", "insights", "team", "plan", "account"];

let session = null;

/** @returns {object|null} The saved session for this tab, or null. */
export function readSession() {
  try {
    const saved = JSON.parse(sessionStorage.getItem(SESSION_KEY) || "null");
    return saved && saved.access ? saved : null;
  } catch {
    return null;
  }
}

/**
 * Save the session for this tab.
 * @param {object|null} value The session, or null to clear it.
 */
export function saveSession(value) {
  session = value;
  try {
    if (value) sessionStorage.setItem(SESSION_KEY, JSON.stringify(value));
    else sessionStorage.removeItem(SESSION_KEY);
  } catch {
    // Storage unavailable: the session lasts until the page closes.
  }
}

/** End the session on the server, then leave for the sign-in page. */
export async function signOut() {
  if (session) await auth("/logout", {}, { token: session.access });
  toSignIn();
}

/** Leave for the sign-in page. */
export function toSignIn() {
  saveSession(null);
  location.replace("/signin/");
}

/** @returns {Promise<boolean>} Whether the session could be renewed. */
async function renew() {
  if (!session || !session.refresh) return false;
  const result = await auth("/token?grant_type=refresh_token", { refresh_token: session.refresh });
  if (result.status !== 200 || !result.data.access_token) return false;
  saveSession({ access: result.data.access_token, refresh: result.data.refresh_token, email: session.email });
  return true;
}

/**
 * Set a new password for the signed-in person, renewing the session once if it has expired.
 * @param {string} password The new password.
 * @param {string} [current] The current password, sent so the provider can check it.
 * @returns {Promise<{status: number, data: any}>} The identity provider's answer. status 0 means no answer.
 */
export async function setPassword(password, current = "") {
  const body = current ? { password, current_password: current } : { password };
  const call = () => auth("/user", body, { method: "PUT", token: session.access });
  let answer = await call();
  if (answer.status === 401 && (await renew())) answer = await call();
  return answer;
}

/**
 * Call the owner API, renewing the session once if it has expired. A non-GET call always sends a body, because the
 * API's host refuses a body-less POST: JSON by default, or the raw bytes of a file when `raw` is given.
 * @param {string} path The path after /owner.
 * @param {{method?: string, body?: object, raw?: {type: string, body: ArrayBuffer}}} [options] The method, and
 *   either a JSON body or a file's content type and bytes.
 * @returns {Promise<{status: number, data: any}>} The answer. status 0 means no answer.
 */
export async function owner(path, options = {}) {
  const method = options.method || "GET";
  const call = async () => {
    const init = { method, headers: { Authorization: `Bearer ${session.access}` } };
    if (options.raw) {
      init.headers["Content-Type"] = options.raw.type;
      init.body = options.raw.body;
    } else if (method !== "GET") {
      init.headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(options.body || {});
    }
    try {
      const response = await fetch(`${API_URL}/owner${path}`, init);
      let body = null;
      try {
        body = await response.json();
      } catch {
        body = null;
      }
      return { status: response.status, data: body };
    } catch {
      return { status: 0, data: null };
    }
  };
  let answer = await call();
  if (answer.status === 401 && (await renew())) answer = await call();
  if (answer.status === 401) toSignIn();
  return answer;
}

/**
 * Read the public answer for a business: its currency, time zone, payment options and booking window.
 * @param {string} slug The business slug.
 * @returns {Promise<any>} The business part of the answer, or null.
 */
export async function publicBusiness(slug) {
  try {
    const response = await fetch(`${API_URL}/businesses/${slug}/services`);
    const body = response.ok ? await response.json() : null;
    return body && body.business ? body.business : null;
  } catch {
    return null;
  }
}

/**
 * The business's booking page address.
 * @param {string} slug The business slug.
 * @returns {string} The address.
 */
export function bookingLink(slug) {
  return `${BOOKING_URL}/book/${slug}`;
}

/**
 * Show a message in a box, or hide it.
 * @param {string} id The box id.
 * @param {string} message The message, or "".
 * @param {boolean} [good] Whether it is good news (otherwise a warning).
 */
export function notice(id, message, good = false) {
  const box = document.getElementById(id);
  box.textContent = message;
  box.hidden = !message;
  box.className = good ? "notice" : "notice warn";
}

/**
 * Describe the business's plan for the plan card and plan screen.
 * @param {object} b The business from /owner/me.
 * @returns {{name: string, note: string, fraction: number, trialLeft: number}} The description.
 */
export function describePlan(b) {
  const now = new Date();
  const trialLeft = b.trial_ends_at ? Math.ceil((new Date(b.trial_ends_at) - now) / 86400000) : 0;
  const onTrial = b.plan === "free" && trialLeft > 0;
  const name = onTrial ? `${PLAN_NAMES[b.trial_plan] || "Starter"} trial` : PLAN_NAMES[b.plan] || b.plan;
  if (onTrial) {
    return {
      name,
      note: `${trialLeft} ${trialLeft === 1 ? "day" : "days"} left. No card needed during your trial.`,
      fraction: Math.min(1, trialLeft / TRIAL_DAYS),
      trialLeft,
    };
  }
  if (b.plan_status === "past_due") {
    return {
      name,
      note: "Your last payment didn't go through. Update your card to keep your plan.",
      fraction: 1,
      trialLeft,
    };
  }
  if (b.plan_ends_at) {
    // The business's own time zone, so the day matches where the business is, not where the viewer is.
    const day = new Intl.DateTimeFormat("en-GB", {
      timeZone: b.time_zone || "Europe/London",
      day: "numeric",
      month: "long",
    }).format(new Date(b.plan_ends_at));
    return { name, note: `Cancelled. You keep it until ${day}, then move to Free.`, fraction: 1, trialLeft };
  }
  if (b.plan === "free") {
    return {
      name,
      note: b.trial_ends_at ? "Your trial has ended. Upgrade any time." : "Upgrade any time.",
      fraction: 0,
      trialLeft,
    };
  }
  return { name, note: "Thanks for being on a paid plan.", fraction: 1, trialLeft };
}

/** Whether the person has folded the side menu away. theme.js applies it before the page is drawn. */
const MENU_KEY = "scheduler-menu";

/**
 * Fold or unfold the side menu, and remember it.
 * @param {HTMLButtonElement} button The Hide menu button.
 * @param {boolean} closed Whether the menu is folded.
 */
function showMenu(button, closed) {
  document.documentElement.dataset.sideMenu = closed ? "closed" : "open";
  const words = closed ? "Expand menu" : "Hide menu";
  button.setAttribute("aria-expanded", String(!closed));
  button.querySelector(".label").textContent = words;
  button.dataset.name = words;
  // Folded, only the icons show, so each gets its name as a tooltip.
  for (const item of document.querySelectorAll("#side [data-name]")) {
    if (closed) item.title = item.dataset.name;
    else item.removeAttribute("title");
  }
}

/** @returns {HTMLElement} The Scheduler mark and name. */
function platformMark() {
  return el("span", { class: "platform" }, icon("mark"), el("span", { class: "label" }, "Scheduler"));
}

/**
 * Build the side menu and the phone menu.
 * Staff get only the screens they may open, with no plan or More links.
 * @param {string} current The key of this page in the menu.
 * @param {object} b The signed-in person's business.
 */
function drawFrame(current, b) {
  const staff = b.role === "staff";
  const plan = describePlan(b);
  const link = (key, label, href) =>
    el(
      "a",
      {
        href,
        class: key === current ? "on" : null,
        "aria-current": key === current ? "page" : null,
        "data-name": label,
      },
      icon(key),
      el("span", { class: "label" }, label),
    );
  const onTrial = b.plan === "free" && plan.trialLeft > 0;
  const planLine = onTrial
    ? `${plan.name} · ${plan.trialLeft} ${plan.trialLeft === 1 ? "day" : "days"} left`
    : plan.name;
  const badge = () =>
    el("span", { class: "biz-badge", "aria-hidden": "true" }, (b.name.trim()[0] || "?").toUpperCase());
  const signOutButton = el(
    "button",
    { type: "button", class: "signout", "data-name": "Sign out" },
    icon("signout"),
    el("span", { class: "label" }, "Sign out"),
  );
  signOutButton.addEventListener("click", signOut);
  const planLink = link("plan", "Plan and billing", "/app/plan/");
  if (b.plan_status === "past_due") planLink.append(el("span", { class: "menu-flag" }, "Payment due"));
  const heading = (title) => el("span", { class: "menu-group" }, el("span", { class: "label" }, title));
  const collapse = el(
    "button",
    { type: "button", class: "collapse" },
    icon("collapse"),
    el("span", { class: "label" }),
  );
  fill(
    document.getElementById("side"),
    el(
      "div",
      { class: "biz", "data-name": b.name },
      badge(),
      el("span", { class: "biz-text label" }, el("strong", {}, b.name), el("span", {}, staff ? "Staff" : planLine)),
    ),
    collapse,
    el(
      "nav",
      { class: "menu", "aria-label": "Main menu" },
      ...groupMenu(b.role, MENU, MENU_GROUPS).flatMap(({ title, items }) => [
        heading(title),
        ...items.map(([key, label, href]) => link(key, label, href)),
      ]),
      heading("Account"),
      link("account", "Your account", "/app/account/"),
      staff ? null : planLink,
      signOutButton,
    ),
    platformMark(),
  );
  showMenu(collapse, document.documentElement.dataset.sideMenu === "closed");
  collapse.addEventListener("click", () => {
    const closed = document.documentElement.dataset.sideMenu !== "closed";
    showMenu(collapse, closed);
    try {
      localStorage.setItem(MENU_KEY, closed ? "closed" : "open");
    } catch {
      // Storage unavailable: the choice lasts until the page closes.
    }
  });

  // On a phone there is no side menu, so the business and the mark sit above the page.
  const main = document.querySelector(".main");
  if (main && !main.querySelector(".mobile-head")) {
    main.prepend(
      el(
        "div",
        { class: "mobile-head" },
        el("span", { class: "mobile-biz" }, badge(), el("strong", {}, b.name)),
        platformMark(),
      ),
    );
  }

  const tab = (key, label, href, on, here) =>
    el("a", { href, class: on ? "on" : null, "aria-current": here ? "page" : null }, icon(key), label);
  fill(
    document.getElementById("bottom"),
    ...menuFor(b.role, MENU)
      .filter(([key]) => staff || PHONE_MENU.includes(key))
      .map(([key, label, href]) => tab(key, label, href, key === current, key === current)),
    staff
      ? tab("account", "Account", "/app/account/", current === "account", current === "account")
      : tab("more", "More", "/app/more/", MORE_PAGES.includes(current), current === "more"),
  );
}

/**
 * Start an owner page: check the session, load the business and draw the frame.
 * Without a session it goes to sign-in; without a business it goes to the set-up screen.
 * @param {string} current The key of the current page, or "" for pages outside the menu.
 * @returns {Promise<{business: object, slug: string, role: string, permissions: object|null}|null>} The business, who
 *   is using it and, for staff, their switches; or null when the page is leaving.
 */
export async function startOwnerPage(current) {
  session = readSession();
  if (!session) {
    toSignIn();
    return null;
  }
  const me = await owner("/me");
  if (me.status !== 200 || !me.data || !Array.isArray(me.data.businesses)) {
    if (me.status !== 401) notice("app-msg", "This page couldn't load. Check your connection and refresh the page.");
    return null;
  }
  if (!me.data.businesses.length) {
    location.replace("/app/setup/");
    return null;
  }
  const business = me.data.businesses[0];
  drawFrame(current, business);
  if (business.role === "staff") {
    if (business.team_access === false) {
      notice("app-msg", "Team access is paused for this business. Ask the owner.");
      return null;
    }
    if (!staffMayOpen(current)) {
      location.replace("/app/");
      return null;
    }
  }
  return {
    business,
    slug: business.slug,
    role: business.role,
    permissions: business.permissions || null,
  };
}

/**
 * The chip for a booking's payment state.
 * @param {object} b The booking.
 * @param {string} currency ISO 4217 code.
 * @returns {HTMLElement} The chip.
 */
export function bookingChip(b, currency) {
  const price = money(b.price_minor, currency);
  if (b.status === "cancelled") {
    const refunded = b.payment_status === "refunded";
    return el(
      "span",
      { class: refunded ? "chip cancelled refunded" : "chip cancelled" },
      refunded ? "Cancelled, refunded" : "Cancelled",
    );
  }
  if (b.status === "pending_payment" || b.payment_status === "awaiting") {
    return el("span", { class: "chip waiting" }, "Awaiting payment");
  }
  if (b.payment_status === "paid") return el("span", { class: "chip online" }, `Paid online ${price}`);
  if (b.payment_status === "at_venue") return el("span", { class: "chip venue" }, `Pay at venue ${price}`);
  return el("span", { class: "chip free" }, b.price_minor ? price : "Free");
}

/** @returns {string} The email of the signed-in owner, or "". */
export function sessionEmail() {
  return (session && session.email) || "";
}

/** @returns {string} The access token of the signed-in owner, or "". */
export function accessToken() {
  return (session && session.access) || "";
}

/** Load the current session without drawing anything, for pages that only need to call the API. */
export function useSession() {
  session = readSession();
  return session;
}
