// The banner about this month's customer emails: what the server's count reads as. No page access, so it can be tested.

/**
 * Say what the banner should read. Below 80 percent, or for an answer that is not understood, there is no banner.
 * @param {unknown} data The answer from GET /email-usage.
 * @returns {string | null} The words, or null for no banner.
 */
export function limitBanner(data) {
  const { sent, limit, state, held } = data ?? {};
  if (![sent, limit].every((value) => Number.isInteger(value) && value >= 0)) return null;
  if (state === "near") {
    return `You've used ${sent} of your ${limit} customer emails this month. Reminders will stop when you reach ${limit}.`;
  }
  if (state === "reached") {
    const waiting =
      Number.isInteger(held) && held > 0
        ? ` ${held === 1 ? "1 reminder due now is" : `${held} reminders due now are`} being held back.`
        : "";
    return `You've reached this month's limit of ${limit} customer emails. Reminders are paused until next month.${waiting} Confirmations and cancellations are still sent.`;
  }
  return null;
}
