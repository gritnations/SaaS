// The site root. It holds no page of its own: it sends each kind of link that lands here to the right page.
// Links land here from sign-up confirmation emails, password reset emails, Stripe's return after set-up or
// payment, and older booking and manage links. Tokens after "#" are never sent to a server.

import { auth } from "./auth.js";
import { BOOKING_URL } from "./config.js";
import { emailLinkFrom, sessionFrom, verifyBody } from "./email-link.js";
import { secretFrom } from "./team-model.js";

const SESSION_KEY = "gn_owner_session";
const query = new URLSearchParams(location.search);

/**
 * Read the email from a session token's claims.
 * @param {string} token The access token.
 * @returns {string} The email, or "".
 */
function emailFrom(token) {
  try {
    let part = token.split(".")[1].replace(/-/g, "+").replace(/_/g, "/");
    while (part.length % 4) part += "=";
    const bytes = Uint8Array.from(atob(part), (c) => c.charCodeAt(0));
    return JSON.parse(new TextDecoder().decode(bytes)).email || "";
  } catch {
    return "";
  }
}

/**
 * Read the invitation secret that was saved with the account when someone signed up from an invitation link.
 * @param {string} token The access token.
 * @returns {string} The secret, or "".
 */
function inviteFrom(token) {
  try {
    let part = token.split(".")[1].replace(/-/g, "+").replace(/_/g, "/");
    while (part.length % 4) part += "=";
    const bytes = Uint8Array.from(atob(part), (c) => c.charCodeAt(0));
    return secretFrom(JSON.parse(new TextDecoder().decode(bytes)).user_metadata?.join_token || "");
  } catch {
    return "";
  }
}

/** @returns {boolean} Whether this tab has a signed-in owner. */
function signedIn() {
  try {
    const saved = JSON.parse(sessionStorage.getItem(SESSION_KEY) || "null");
    return Boolean(saved && saved.access);
  } catch {
    return false;
  }
}

/**
 * Work out where a link that landed here should go.
 * @param {string} hashText The address after "#", without the "#".
 * @returns {string} Where to go.
 */
function destination(hashText) {
  const hash = new URLSearchParams(hashText);
  const business = query.get("b") || "";
  if (/^[a-z0-9][a-z0-9-]{1,38}[a-z0-9]$/.test(business)) {
    return `${BOOKING_URL}/book/${business}${/^(paid|unpaid)=/.test(hashText) ? `#${hashText}` : ""}`;
  }
  if (hashText.startsWith("manage=")) return `${BOOKING_URL}/manage/#${hashText.slice("manage=".length)}`;

  const token = hash.get("access_token");
  const type = hash.get("type") || "";
  if (token && type === "recovery") return `/signin/#${hashText}`;
  if (token && /^(signup|email|magiclink|signin)$/.test(type)) {
    try {
      sessionStorage.setItem(
        SESSION_KEY,
        JSON.stringify({ access: token, refresh: hash.get("refresh_token") || "", email: emailFrom(token) }),
      );
    } catch {
      return "/signin/";
    }
    // Someone who signed up from an invitation link goes back to it to join the team.
    const invite = type === "signup" ? inviteFrom(token) : "";
    if (invite) return `/join/#${invite}`;
    // A new sign-up has no business yet, so it goes straight to set-up, which forwards anyone who already has one.
    return type === "signup" ? "/app/setup/" : "/app/";
  }
  if (hash.get("error") || hash.get("error_description")) return "/signin/?link=expired";

  const billing = /^billing=(done|cancelled|portal)$/.exec(hashText);
  if (billing) return `/app/plan/#billing=${billing[1]}`;
  const payments = /^payments=(done|retry)$/.exec(hashText);
  if (payments) return `/app/payments/#payments=${payments[1]}`;

  if (hashText === "signin") return "/signin/";
  const go = { "go=today": "/app/", "go=services": "/app/services/", "go=payments": "/app/payments/" }[hashText];
  if (go) return go;

  return signedIn() ? "/app/" : "/home/";
}

/**
 * Work out where to go, first swapping a confirmation email's token hash for a session.
 * A reset link is passed to the sign-in page, which swaps it there.
 * @returns {Promise<string>} Where to go.
 */
async function route() {
  const hashText = location.hash.slice(1);
  const link = emailLinkFrom(hashText);
  if (!link) return destination(hashText);
  if (!link.tokenHash) return "/signin/?link=expired";
  if (link.kind === "reset") return `/signin/#reset=${link.tokenHash}`;
  const session = sessionFrom(await auth("/verify", verifyBody(link)));
  if (!session) return "/signin/?link=expired";
  return destination(new URLSearchParams({ ...session, type: "signup" }).toString());
}

route().then((place) => location.replace(place));
