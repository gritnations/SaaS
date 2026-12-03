// The Plan screen's list of payments and invoices: what each row shows. No page access here, so it can be tested.

/** What each invoice status reads as on the page. */
export const STATUS_LABELS = {
  paid: "Paid",
  open: "Due",
  void: "Cancelled",
  uncollectible: "Not paid",
};

/**
 * Keep a link only when it is an https:// address.
 * @param {unknown} url A link from the server.
 * @returns {string} The link, or "" when there is none to show.
 */
function safeLink(url) {
  return typeof url === "string" && /^https:\/\/[^\s/?#]+/.test(url) ? url : "";
}

/**
 * Turn the server's invoices into the rows the page shows, newest first as the server sends them.
 * An invoice with an unknown status or missing amount is left out.
 * @param {unknown} invoices The `invoices` list from the server.
 * @param {string} [timeZone] The time zone to show dates in; the viewer's own when left out.
 * @returns {{date: string, amount: string, status: string, page: string, pdf: string}[]} The rows.
 */
export function invoiceRows(invoices, timeZone) {
  if (!Array.isArray(invoices)) return [];
  const dates = new Intl.DateTimeFormat("en-GB", { day: "numeric", month: "short", year: "numeric", timeZone });
  const rows = [];
  for (const invoice of invoices) {
    if (!invoice || !Object.hasOwn(STATUS_LABELS, invoice.status)) continue;
    if (typeof invoice.amount_minor !== "number" || !/^[A-Z]{3}$/.test(invoice.currency || "")) continue;
    const created = new Date(invoice.created);
    if (Number.isNaN(created.getTime())) continue;
    rows.push({
      date: dates.format(created),
      amount: new Intl.NumberFormat("en-GB", { style: "currency", currency: invoice.currency }).format(
        invoice.amount_minor / 100,
      ),
      status: STATUS_LABELS[invoice.status],
      page: safeLink(invoice.page_url),
      pdf: safeLink(invoice.pdf_url),
    });
  }
  return rows;
}
