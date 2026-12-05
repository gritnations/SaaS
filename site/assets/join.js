// Join a team: someone opens the link in an invitation email. They see which business invited them, make a password
// (or sign in) and join. The link's secret is read from the part of the address after "#", which a browser never
// sends to a server, and is taken out of the address at once. It is kept only in memory, never in browser storage:
// going to the sign-in page carries it after "#join=". All text reaches the page through textContent.

import { DASHBOARD, NOT_CONFIGURED, auth, passwordToggle, say, setError, startOwnerSession } from "./auth.js";
import { API_URL } from "./config.js";
import { owner, readSession, saveSession, useSession } from "./owner.js";
import { newPasswordProblem, weakPasswordMessage } from "./account-model.js";
import { secretFrom } from "./team-model.js";

const input = (id) => document.getElementById(id);
let secret = "";
let invited = { business_name: "", name: "", email: "" };

/**
 * Show one of the page's views and hide the others.
 * @param {"loading"|"invalid"|"join"|"done"} name The view.
 */
function show(name) {
  for (const view of ["loading", "invalid", "join", "done"]) input(`${view}-view`).hidden = view !== name;
  const heading = input(`${name}-h`);
  if (heading) heading.focus();
}

/** Forget the secret once it has been used or handed on. */
function forget() {
  secret = "";
}

/** Go to the sign-in page, carrying the secret after "#" so it comes back here afterwards. */
function toSignInWithSecret() {
  location.assign(`/signin/#join=${secret}`);
}

/**
 * Ask the server what the link is for. No sign-in is needed: the secret is the proof.
 * @returns {Promise<{business_name: string, name: string, email: string}|null>} The answer, or null when it is not valid.
 */
async function preview() {
  try {
    const response = await fetch(`${API_URL}/owner/invitations/preview`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ token: secret }),
    });
    return response.ok ? await response.json() : null;
  } catch {
    return null;
  }
}

/** Join the team with the signed-in account. */
async function join() {
  const button = input("join-btn");
  say("join-msg", "");
  button.disabled = true;
  button.textContent = "Joining…";
  const result = await owner("/invitations/accept", { method: "POST", body: { token: secret } });
  if (result.status === 200) {
    forget();
    location.replace("/app/");
    return;
  }
  button.disabled = false;
  button.textContent = "Join the team";
  say(
    "join-msg",
    result.data && typeof result.data.detail === "string"
      ? result.data.detail
      : "You couldn't join just now. Please try again.",
  );
}

/**
 * Whether a sign-up answer means the email already has an account.
 * @param {{status: number, data: any}} result The answer.
 * @returns {boolean} Whether the account exists.
 */
function alreadyExists(result) {
  const user = result.data.user || result.data;
  const noIdentities = result.status === 200 && user && Array.isArray(user.identities) && user.identities.length === 0;
  return noIdentities || /^(user_already_exists|email_exists)$/.test(result.data.error_code || result.data.code || "");
}

/**
 * Check the form and show what needs fixing.
 * @returns {boolean} Whether it can be sent.
 */
function validate() {
  const errors = {
    password: newPasswordProblem(input("password").value),
    terms: input("terms").checked ? "" : "Please accept the terms to create your account.",
  };
  for (const id of ["password", "terms"]) setError(id, errors[id]);
  const first = ["password", "terms"].find((id) => errors[id]);
  if (first) input(first).focus();
  return !first;
}

/**
 * Make the account, saving the secret with it, so the confirmation link can bring them back here.
 * @param {SubmitEvent} event The submit event.
 */
async function createAccount(event) {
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
  const result = await auth(`/signup?redirect_to=${encodeURIComponent(DASHBOARD)}`, {
    email: invited.email,
    password: input("password").value,
    data: { join_token: secret },
  });
  button.disabled = false;
  button.textContent = "Create account and join";
  if (alreadyExists(result)) {
    setError("email", "This email already has an account. Use Sign in below to join with it.");
    return;
  }
  if (result.status === 200 && result.data.access_token) {
    startOwnerSession(result.data, invited.email, secret);
    return;
  }
  if (result.status === 200) {
    input("password").value = "";
    input("done-email").textContent = invited.email;
    forget();
    show("done");
    return;
  }
  const messages = {
    0: "We couldn't reach the sign-up service. Check your connection and try again.",
    422: weakPasswordMessage(result.data),
    429: "Too many attempts. Please wait a few minutes and try again.",
  };
  say("form-msg", messages[result.status] || "Your account couldn't be created right now. Please try again.");
}

/** Start the page. */
async function start() {
  secret = secretFrom(location.hash);
  history.replaceState(null, "", location.pathname);
  if (!secret) {
    // The page keeps no copy of the link, so a refresh or a bare visit lands here.
    input("invalid-text").textContent =
      "Open the link in your invitation email again. For your security, this page doesn't keep a copy of it.";
    show("invalid");
    return;
  }
  const found = await preview();
  if (!found) {
    forget();
    show("invalid");
    return;
  }
  invited = found;
  input("who").textContent = found.name;
  input("business").textContent = found.business_name;
  // A name that already ends a sentence, such as "Example Ltd.", isn't followed by a second full stop.
  input("business-stop").hidden = /[.!?]$/.test(found.business_name);
  input("email").value = found.email;
  input("invited-email").textContent = found.email;
  passwordToggle("pw-toggle", "password");
  input("join-form").addEventListener("submit", createAccount);
  input("have-account").addEventListener("click", toSignInWithSecret);
  input("join-btn").addEventListener("click", join);
  input("switch-btn").addEventListener("click", async () => {
    const current = readSession();
    if (current) await auth("/logout", {}, { token: current.access });
    saveSession(null);
    toSignInWithSecret();
  });
  const session = readSession() && useSession();
  if (!session) {
    input("signup-box").hidden = false;
  } else if (String(session.email || "").toLowerCase() === found.email.toLowerCase()) {
    input("signedin-email").textContent = session.email;
    input("signedin-box").hidden = false;
  } else {
    input("mismatch-box").hidden = false;
  }
  show("join");
}

saveSession(readSession());
start();
