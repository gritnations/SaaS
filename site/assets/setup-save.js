// Saves what the owner has confirmed on the set-up steps, and runs the "These are right" control on the Services and
// Opening hours screens. All text reaches the page through textContent.

import { owner } from "./owner.js";

const input = (id) => document.getElementById(id);

/**
 * Save a change to the business's set-up steps. Sending the same change again is safe.
 * @param {string} slug The business slug.
 * @param {object} change For example { services_checked: true } or { hidden: false }.
 * @returns {Promise<boolean>} Whether it was saved.
 */
export async function saveSetup(slug, change) {
  const result = await owner(`/businesses/${slug}/setup`, { method: "PATCH", body: change });
  return result.status === 200;
}

/**
 * Show "These are right" while a step is unconfirmed. Pressing it, or saving a change, confirms the step. It is put
 * away while there are edits on screen, so that it never seems to confirm values that are not saved yet.
 * @param {string} slug The business slug.
 * @param {"services_checked"|"hours_checked"} step Which step this screen confirms.
 * @param {HTMLElement} editor The element holding the values being confirmed.
 * @returns {{saved: () => Promise<void>}} Call saved() after a change has been saved.
 */
export function wireConfirm(slug, step, editor) {
  const box = input("confirm");
  const button = input("confirm-btn");
  let settled = false;
  let confirmed = false;
  const putAway = () => {
    settled = true;
    box.hidden = true;
  };
  const say = (text) => {
    input("confirm-msg").textContent = text;
  };
  const failed = "That couldn't be saved. Check your connection and try again.";
  editor.addEventListener("input", putAway);
  editor.addEventListener("click", (event) => {
    if (event.target.closest("button.mini, button.chip-btn")) putAway();
  });
  button.addEventListener("click", async () => {
    button.disabled = true;
    const saved = await saveSetup(slug, { [step]: true });
    button.disabled = false;
    if (saved) {
      confirmed = true;
      putAway();
    }
    say(saved ? "Thanks. This step is ticked on your Today page." : failed);
  });
  owner(`/businesses/${slug}/setup`).then((result) => {
    if (result.status !== 200 || !result.data) return;
    if (result.data[step]) confirmed = true;
    if (!settled) box.hidden = confirmed;
  });
  return {
    saved: async () => {
      putAway();
      if (await saveSetup(slug, { [step]: true })) {
        confirmed = true;
        say("");
      } else if (!confirmed) {
        // The values were saved but the tick was not: bring the button back so the owner can record it.
        box.hidden = false;
        say(failed);
      }
    },
  };
}
