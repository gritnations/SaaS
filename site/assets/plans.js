// Plan prices: the one place they are set on the site.
// These are the current demo values. Prices are not final. Later an admin screen will let the founders change them,
// so keep this shape: one entry per plan, with the amount in whole pounds.
// Pages mark price text with data-plan-amount and data-plan-label; fillPrices() writes these values into the page.

export const PLANS = {
  free: { name: "Free", amount: 0, label: "" },
  starter: { name: "Starter", amount: 9, label: "test price" },
  pro: { name: "Pro", amount: 29, label: "test price" },
};

/** @param {string} key A plan key from PLANS, such as "starter". @returns {string} For example "£9 a month (test price)". */
export function priceText(key) {
  const plan = PLANS[key];
  const amount = `£${plan.amount}`;
  return plan.label ? `${amount} (${plan.label})` : amount;
}

/**
 * Write the configured amounts and labels into the page.
 * @param {ParentNode} root The part of the page to update.
 */
export function fillPrices(root = document) {
  root.querySelectorAll("[data-plan-amount]").forEach((el) => {
    const plan = PLANS[el.dataset.planAmount];
    if (plan) el.textContent = `£${plan.amount}`;
  });
  root.querySelectorAll("[data-plan-label]").forEach((el) => {
    const plan = PLANS[el.dataset.planLabel];
    if (plan) el.textContent = plan.label;
  });
}
