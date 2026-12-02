// Owner Team screen: invite staff, switch on what each may do, send an invitation again or withdraw it, and remove
// staff. All text reaches the page through textContent.

import { el, fill } from "./gn.js";
import { notice, owner, startOwnerPage } from "./owner.js";
import { SWITCHES, invitationStatus } from "./team-model.js";

const input = (id) => document.getElementById(id);
let slug = "";
let state = { staff: [], invitations: [], limit: 2, access_allowed: true };
const dateFormat = new Intl.DateTimeFormat("en-GB", { day: "numeric", month: "long", year: "numeric" });

/**
 * Read the reason the server gave, if it gave one in words.
 * @param {{data: object|null}} result The answer from the owner API.
 * @param {string} fallback What to say when it gave none.
 * @returns {string} The words.
 */
function reason(result, fallback) {
  return result.data && typeof result.data.detail === "string" ? result.data.detail : fallback;
}

/** Draw the places used, the invitation form and the staff and invitation lists from the saved state. */
function draw() {
  const used = state.staff.length + state.invitations.filter((i) => !i.expired).length;
  input("plan-note").hidden = state.access_allowed;
  input("invite-panel").hidden = !state.access_allowed;
  input("places").textContent =
    `${used} of ${state.limit} places used, counting invitations still open. They get an email with a link; they make a password and join. Everything starts off: you choose what they may do.`;
  input("invite-send").disabled = used >= state.limit;
  fill(
    input("staff-list"),
    ...(state.staff.length
      ? state.staff.map(staffCard)
      : [el("p", { class: "muted small" }, "No staff yet. Invite someone above.")]),
  );
  input("invitations-panel").hidden = !state.invitations.length;
  fill(input("invite-list"), ...state.invitations.map(invitationRow));
}

/**
 * One staff member with their switches and a way to remove them.
 * @param {{id: string, name: string, permissions: object}} member The staff member.
 * @returns {HTMLElement} The card.
 */
function staffCard(member) {
  const message = el("p", { class: "small", role: "status" });
  const switches = SWITCHES.map((item) => {
    const box = el("input", { type: "checkbox", id: `sw-${member.id}-${item.key}` });
    box.checked = Boolean(member.permissions[item.key]);
    box.addEventListener("change", async () => {
      box.disabled = true;
      const result = await owner(`/businesses/${slug}/team/members/${member.id}`, {
        method: "PATCH",
        body: { [item.key]: box.checked },
      });
      box.disabled = false;
      if (result.status === 200 && result.data) {
        member.permissions = result.data.permissions;
        message.className = "small ok";
        message.textContent = "Saved ✓ It applies from their next action.";
        return;
      }
      box.checked = !box.checked;
      message.className = "small error";
      message.textContent = reason(result, "That couldn't be saved. Please try again.");
    });
    return el(
      "label",
      { class: "check-row compact", for: box.id },
      box,
      el("span", {}, el("strong", {}, item.label), el("br"), el("span", { class: "small muted" }, item.note)),
    );
  });
  const ask = el("div", { class: "confirm", hidden: true });
  const start = el("button", { type: "button", class: "chip-btn" }, "Remove from team");
  const yes = el("button", { type: "button", class: "btn small" }, "Yes, remove them");
  const keep = el("button", { type: "button", class: "btn ghost small" }, "Keep them");
  ask.append(
    el(
      "p",
      { class: "small" },
      `Remove ${member.name}? They lose access straight away. Bookings they added or cancelled keep their name.`,
    ),
    el("div", { class: "row" }, yes, keep),
  );
  start.addEventListener("click", () => {
    ask.hidden = false;
    start.hidden = true;
  });
  keep.addEventListener("click", () => {
    ask.hidden = true;
    start.hidden = false;
  });
  yes.addEventListener("click", async () => {
    yes.disabled = true;
    const result = await owner(`/businesses/${slug}/team/members/${member.id}/remove`, { method: "POST" });
    if (result.status === 200 && result.data) {
      state = result.data;
      draw();
      notice("staff-msg", `${member.name} has been removed.`, true);
      return;
    }
    yes.disabled = false;
    message.className = "small error";
    message.textContent = reason(result, "They couldn't be removed right now. Please try again.");
  });
  return el(
    "div",
    { class: "team-card" },
    el("h3", {}, member.name),
    el("p", { class: "small muted" }, "Switch on what this person may do. Everything is off until you do."),
    ...switches,
    el("div", { class: "row" }, start),
    ask,
    message,
  );
}

/**
 * One invitation with Send again and Withdraw.
 * @param {{id: string, name: string, email: string, expired: boolean, expires_at: string}} invitation The invitation.
 * @returns {HTMLElement} The row.
 */
function invitationRow(invitation) {
  const message = el("p", { class: "small", role: "status" });
  const again = el("button", { type: "button", class: "btn ghost small" }, "Send again");
  const withdraw = el("button", { type: "button", class: "btn ghost small" }, "Withdraw");
  again.addEventListener("click", async () => {
    again.disabled = true;
    const result = await owner(`/businesses/${slug}/team/invitations/${invitation.id}/resend`, { method: "POST" });
    again.disabled = false;
    if (result.status === 200 && result.data) {
      await load();
      notice(
        "open-msg",
        result.data.email_sent
          ? `Sent again to ${invitation.email}. The earlier link no longer works.`
          : "A new link was made but the email didn't go. Try Send again in a minute.",
        Boolean(result.data.email_sent),
      );
      return;
    }
    message.className = "small error";
    message.textContent = reason(result, "It couldn't be sent right now. Please try again.");
  });
  withdraw.addEventListener("click", async () => {
    withdraw.disabled = true;
    const result = await owner(`/businesses/${slug}/team/invitations/${invitation.id}/cancel`, { method: "POST" });
    if (result.status === 200 && result.data) {
      state = result.data;
      draw();
      notice("open-msg", `The invitation to ${invitation.email} was withdrawn. Its link no longer works.`, true);
      return;
    }
    withdraw.disabled = false;
    message.className = "small error";
    message.textContent = reason(result, "It couldn't be withdrawn right now. Please try again.");
  });
  return el(
    "div",
    { class: "team-card" },
    el("h3", {}, invitation.name),
    el("p", { class: "small" }, invitation.email),
    el("p", { class: "small muted" }, invitationStatus(invitation, dateFormat)),
    el("div", { class: "row" }, again, withdraw),
    message,
  );
}

/** Load the team and draw it. */
async function load() {
  const result = await owner(`/businesses/${slug}/team`);
  if (result.status !== 200 || !result.data) {
    fill(input("staff-list"), el("p", { class: "muted" }, "Your team couldn't load. Refresh the page to try again."));
    return;
  }
  state = result.data;
  draw();
}

/**
 * Send an invitation from the form.
 * @param {SubmitEvent} event The submit event.
 */
async function invite(event) {
  event.preventDefault();
  notice("invite-msg", "");
  const name = input("invite-name").value.trim();
  const email = input("invite-email").value.trim();
  if (!name) return notice("invite-msg", "Enter their name.");
  if (!/^[^@\s]{1,64}@[^@\s]+\.[^@\s]+$/.test(email))
    return notice("invite-msg", "Enter an email like name@example.com.");
  input("invite-send").disabled = true;
  const result = await owner(`/businesses/${slug}/team/invitations`, { method: "POST", body: { name, email } });
  if (result.status === 201 && result.data) {
    input("invite-form").reset();
    await load();
    notice(
      "invite-msg",
      result.data.email_sent
        ? `Invitation sent to ${email}. The link works for 7 days.`
        : `The invitation was saved but the email didn't go. Use Send again below in a minute.`,
      Boolean(result.data.email_sent),
    );
    return;
  }
  input("invite-send").disabled = false;
  notice("invite-msg", reason(result, "The invitation couldn't be sent right now. Please try again."));
}

/** Start the page. */
async function start() {
  const page = await startOwnerPage("team");
  if (!page) return;
  slug = page.slug;
  input("invite-form").addEventListener("submit", invite);
  await load();
}

start();
