// What the Payments screen says when an owner comes back from Stripe's set-up.

/**
 * Choose the message for a return from Stripe. Coming back does not mean the form was finished: Stripe sends the
 * owner to the same address if they leave early, so only the current set-up says what is true.
 * @param {string} kind "done" or "retry" from the address, or "" for an ordinary visit.
 * @param {object|null} state The set-up from the server, or null before it has loaded.
 * @returns {{text: string, ok: boolean}|null} The message and whether it is good news, or null for no message.
 */
export function returnMessage(kind, state) {
  if (kind === "retry") {
    return {
      text: "Your Stripe set-up isn't finished yet. Press Continue with Stripe to pick up where you left off.",
      ok: false,
    };
  }
  if (kind !== "done" || !state || !state.available || !state.connected) return null;
  if (state.enabled) return { text: "Stripe is connected. You can now take card payments.", ok: true };
  return {
    text:
      "Card payments aren't on yet. If you left Stripe's form early, press Continue with Stripe. " +
      "If you finished it, they switch on once Stripe has checked your details.",
    ok: false,
  };
}
