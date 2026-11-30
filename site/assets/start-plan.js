// The plan a new owner picks before creating an account. It travels with the login so that set-up, which may happen
// on another device after the confirmation email, does not ask again. The server still decides what a plan includes.

/** The ways a new business can start. */
export const START_PLANS = ["free", "starter", "pro"];

/**
 * Read a picked plan from an address or from the sign-up details saved with the login.
 * @param {unknown} value What was found there.
 * @returns {""|"free"|"starter"|"pro"} The plan, or "" when there is none that is offered.
 */
export function readStartPlan(value) {
  return START_PLANS.includes(value) ? value : "";
}

/** How each choice reads once it is made. Prices are the test prices shown on the Plan screen. */
export const START_PLAN_TEXT = {
  free: { name: "Free plan", note: "No card needed. Free for ever." },
  starter: {
    name: "Starter: free for 14 days",
    note: "No card now. £9 a month (test price) only if you choose to keep it.",
  },
  pro: { name: "Pro: free for 14 days", note: "No card now. £29 a month (test price) only if you choose to keep it." },
};
