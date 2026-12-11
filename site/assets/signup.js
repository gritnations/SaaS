// Owner sign-up: create the login with the identity provider and send the confirmation email.
// The owner picks a plan first. The confirmation link returns to the owner dashboard at the site root, where set-up
// asks for the business details and starts the picked plan, which is saved with the login. All text reaches the page
// through textContent.

import { DASHBOARD, EMAIL, NOT_CONFIGURED, auth, openDashboard, passwordToggle, say, setError } from "./auth.js";
import { newPasswordProblem, strengthLevel, weakPasswordMessage } from "./account-model.js";
import { START_PLAN_TEXT, readStartPlan } from "./start-plan.js";
import { fillPrices } from "./plans.js";

fillPrices();

const form = document.getElementById("signup-form");
const fields = ["email", "password", "terms"];
const input = (id) => document.getElementById(id);
let lastEmail = "";
let startPlan = "";

/**
 * Check every field and show what needs fixing.
 * @returns {boolean} Whether the form can be sent.
 */
function validate() {
  const errors = {
    email: EMAIL.test(input("email").value.trim()) ? "" : "Enter an email like name@example.com.",
    password: newPasswordProblem(input("password").value),
    terms: input("terms").checked ? "" : "Please accept the terms to create your account.",
  };
  for (const id of fields) setError(id, errors[id]);
  const first = fields.find((id) => errors[id]);
  if (first) input(first).focus();
  return !first;
}

/** Show the password strength bars. */
function showStrength() {
  document.querySelector(".strength").dataset.level = String(strengthLevel(input("password").value));
}

/**
 * Whether a sign-up answer means the email already has an account.
 * With email confirmation on, the provider answers an existing email with a user that has no identities.
 * @param {{status: number, data: any}} result The answer.
 * @returns {boolean} Whether the account exists.
 */
function alreadyExists(result) {
  const user = result.data.user || result.data;
  const noIdentities = result.status === 200 && user && Array.isArray(user.identities) && user.identities.length === 0;
  return noIdentities || /^(user_already_exists|email_exists)$/.test(result.data.error_code || result.data.code || "");
}

/** Show the "check your email" step. */
function showDone() {
  input("done-email").textContent = lastEmail;
  input("form-view").hidden = true;
  input("done-view").hidden = false;
  input("resend-msg").hidden = true;
  input("done-h").focus();
}

/**
 * Show the account form for a picked plan.
 * @param {string} plan The plan.
 */
function pickPlan(plan) {
  startPlan = plan;
  input("chosen-name").textContent = START_PLAN_TEXT[plan].name;
  input("chosen-note").textContent = START_PLAN_TEXT[plan].note;
  input("plan-view").hidden = true;
  input("form-view").hidden = false;
}

/**
 * Create the login.
 * @param {SubmitEvent} event The submit event.
 */
async function submit(event) {
  event.preventDefault();
  say("form-msg", "");
  if (!validate()) return;
  if (NOT_CONFIGURED) {
    say("form-msg", "Sign-up is not configured on this page yet.");
    return;
  }
  const button = input("create");
  button.disabled = true;
  button.textContent = "Creating your account…";
  lastEmail = input("email").value.trim();
  const result = await auth(`/signup?redirect_to=${encodeURIComponent(DASHBOARD)}`, {
    email: lastEmail,
    password: input("password").value,
    data: { start_plan: startPlan },
  });
  button.disabled = false;
  button.textContent = "Create account";
  if (alreadyExists(result)) {
    setError("email", "This email already has an account. Sign in, or use Forgot password on the sign-in page.");
    input("email").focus();
    return;
  }
  if (result.status === 200 && result.data.access_token) {
    // Email confirmation is off: hand the new session to the dashboard, which finishes the set-up.
    openDashboard(result.data, "signup");
    return;
  }
  if (result.status === 200) {
    input("password").value = "";
    showStrength();
    showDone();
    return;
  }
  if ((result.data.error_code || result.data.code) === "weak_password") {
    setError("password", weakPasswordMessage(result.data));
    input("password").focus();
    return;
  }
  const messages = {
    0: "We couldn't reach the sign-up service. Check your connection and try again.",
    422: "Check your email address, and choose a stronger password.",
    429: "Too many attempts. Please wait a few minutes and try again.",
  };
  say("form-msg", messages[result.status] || "Your account couldn't be created right now. Please try again.");
}

/** Send the confirmation email again. */
async function resend() {
  const button = input("resend");
  const box = input("resend-msg");
  button.disabled = true;
  const result = await auth(`/resend?redirect_to=${encodeURIComponent(DASHBOARD)}`, {
    type: "signup",
    email: lastEmail,
  });
  button.disabled = false;
  box.hidden = false;
  box.textContent =
    result.status === 200
      ? "Sent again. It can take a minute to arrive."
      : result.status === 429
        ? "Please wait a minute before asking again."
        : "We couldn't send it right now. Please try again.";
}

input("password").addEventListener("input", showStrength);
passwordToggle("pw-toggle", "password");
input("resend").addEventListener("click", resend);
input("restart").addEventListener("click", () => {
  input("done-view").hidden = true;
  input("form-view").hidden = false;
  input("email").value = "";
  input("email").focus();
});
for (const button of document.querySelectorAll("[data-start]")) {
  button.addEventListener("click", () => {
    const plan = readStartPlan(button.dataset.start);
    if (plan) pickPlan(plan);
    input("signup-h").focus();
  });
}
input("change-plan").addEventListener("click", () => {
  input("form-view").hidden = true;
  input("plan-view").hidden = false;
  input("plan-h").focus();
});
form.addEventListener("submit", submit);

// A link may arrive with the plan already picked, as in /signup/?plan=pro.
const linked = readStartPlan(new URLSearchParams(location.search).get("plan"));
if (linked) pickPlan(linked);
