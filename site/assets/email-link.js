// Links in the sign-up confirmation and password reset emails. The emails link to this site, not to the identity
// provider, and carry a one-time token hash after "#" (so it never reaches a server log). The page then swaps it
// for a session. A link scanner that only fetches the page never runs this, so it cannot use the link up.
// Pure functions, with no page or network access, so they can be tested on their own.

/** A token hash as the identity provider writes it into an email. */
const TOKEN_HASH = /^[A-Za-z0-9_-]{16,128}$/;

/**
 * Read an email link from the text after "#".
 * @param {string} hashText The address after "#", without the "#".
 * @returns {{kind: "confirm"|"reset", tokenHash: string}|null} The link, or null when the address holds none.
 *   A link whose token hash is malformed is returned with an empty tokenHash: treat it as expired.
 */
export function emailLinkFrom(hashText) {
  const hash = new URLSearchParams(hashText);
  for (const kind of ["confirm", "reset"]) {
    const value = hash.get(kind);
    if (value !== null) return { kind, tokenHash: TOKEN_HASH.test(value) ? value : "" };
  }
  return null;
}

/**
 * The identity provider's verify request for a link.
 * @param {{kind: "confirm"|"reset", tokenHash: string}} link The link.
 * @returns {{type: string, token_hash: string}} The request body.
 */
export function verifyBody(link) {
  return { type: link.kind === "reset" ? "recovery" : "email", token_hash: link.tokenHash };
}

/**
 * The session in a verify answer, or null when the link was refused, expired or already used.
 * @param {{status: number, data: any}} result The answer.
 * @returns {{access_token: string, refresh_token: string}|null} The session.
 */
export function sessionFrom(result) {
  const data = result && result.data;
  if (!result || result.status !== 200 || !data || typeof data.access_token !== "string" || !data.access_token) {
    return null;
  }
  return {
    access_token: data.access_token,
    refresh_token: typeof data.refresh_token === "string" ? data.refresh_token : "",
  };
}
