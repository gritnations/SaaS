// Your account screen: who is signed in, a new password, and, for the owner, the business details shown to customers.
// Staff see only their own details. All text reaches the page through textContent.

import { accountParts, eyeState, passwordProblem } from "./account-model.js";
import { notice, owner, sessionEmail, setPassword, startOwnerPage } from "./owner.js";

const input = (id) => document.getElementById(id);
let slug = "";

/** Where each time zone a business can be set up in is. */
const ZONE_NAMES = {
  "Europe/London": "United Kingdom",
  "Asia/Dubai": "United Arab Emirates",
  "Asia/Riyadh": "Saudi Arabia",
  "Asia/Qatar": "Qatar",
};

/**
 * Fill the business part from the saved settings.
 * @param {object} s The settings.
 */
function fillBusiness(s) {
  const place = ZONE_NAMES[s.time_zone] || s.time_zone;
  input("s-region").textContent =
    `${place}: times in ${s.time_zone.split("/").pop().replaceAll("_", " ")} time, prices in ${s.currency}. Set when your business was created.`;
  input("s-name").value = s.name || "";
  input("s-contact").value = s.contact_email || "";
  input("s-address").value = s.public_address || "";
  input("s-phone").value = s.public_phone || "";
  input("s-email").value = s.public_email || "";
}

/**
 * Save the business details. Only these fields are sent, so the booking rules in Settings are left as they are.
 * @param {SubmitEvent} event The submit event.
 */
async function saveBusiness(event) {
  event.preventDefault();
  const body = {
    name: input("s-name").value.trim(),
    contact_email: input("s-contact").value.trim(),
    public_address: input("s-address").value.trim(),
    public_phone: input("s-phone").value.trim(),
    public_email: input("s-email").value.trim(),
  };
  if (!body.name) return notice("business-msg", "Enter your business name.");
  input("save-business").disabled = true;
  const result = await owner(`/businesses/${slug}/settings`, { method: "PATCH", body });
  input("save-business").disabled = false;
  if (result.status === 200 && result.data) {
    fillBusiness(result.data);
    notice("business-msg", "Saved. Your booking page shows the new details now.", true);
    return;
  }
  notice(
    "business-msg",
    result.status === 422
      ? "Check the details: valid emails, and an address of at least 3 characters."
      : "Your details couldn't be saved right now. Please try again.",
  );
}

/**
 * Change the signed-in person's password.
 * @param {SubmitEvent} event The submit event.
 */
async function savePassword(event) {
  event.preventDefault();
  const password = input("a-password").value;
  const problem = passwordProblem(password, input("a-repeat").value);
  if (problem) return notice("password-msg", problem);
  input("save-password").disabled = true;
  const result = await setPassword(password);
  input("save-password").disabled = false;
  if (result.status === 200) {
    input("a-password").value = "";
    input("a-repeat").value = "";
    hidePasswords();
    notice("password-msg", "Password changed. Use it next time you sign in.", true);
    return;
  }
  const code = (result.data && (result.data.error_code || result.data.code)) || "";
  notice(
    "password-msg",
    code === "same_password"
      ? "Choose a password different from your current one."
      : code === "weak_password"
        ? "Choose a stronger password."
        : code === "reauthentication_needed"
          ? "For your security, sign out and sign in again, then change your password."
          : "Your password couldn't be changed right now. Please try again.",
  );
}

/**
 * Show or hide the password in the field an eye button belongs to.
 * @param {Event} event The click on the eye button.
 */
function togglePassword(event) {
  const button = /** @type {HTMLButtonElement} */ (event.currentTarget);
  showPassword(button, input(button.dataset.field || "").type === "password");
}

/**
 * Show or hide one password field and set its eye button to match.
 * @param {HTMLButtonElement} button The eye button.
 * @param {boolean} show Whether to show the password.
 */
function showPassword(button, show) {
  const state = eyeState(show);
  input(button.dataset.field || "").type = state.type;
  button.setAttribute("aria-pressed", state.pressed);
  button.setAttribute("aria-label", state.label);
}

/** Hide both password fields again, so a new password is never left on screen. */
function hidePasswords() {
  for (const eye of document.querySelectorAll(".pw-eye")) showPassword(/** @type {HTMLButtonElement} */ (eye), false);
}

/** Start the page. */
async function start() {
  const page = await startOwnerPage("account");
  if (!page) return;
  slug = page.slug;
  const email = sessionEmail();
  input("a-name").textContent = page.business.display_name || "Not set";
  input("a-role").textContent = page.role === "owner" ? "Owner" : "Staff";
  input("a-email").textContent = email || "Not known";
  input("password-form").addEventListener("submit", savePassword);
  for (const eye of document.querySelectorAll(".pw-eye")) eye.addEventListener("click", togglePassword);
  if (!accountParts(page.role).business) {
    input("head-sub").textContent = "Your sign-in details";
    return;
  }
  input("s-holder").textContent = email ? `Main account holder: ${email} (you).` : "";
  input("business-form").hidden = false;
  const result = await owner(`/businesses/${slug}/settings`);
  if (result.status !== 200 || !result.data) {
    notice("business-msg", "Your business details couldn't load. Refresh the page to try again.");
    input("save-business").disabled = true;
    return;
  }
  fillBusiness(result.data);
  input("business-form").addEventListener("submit", saveBusiness);
}

start();
