// Light and dark colours for the owner screens. It loads in the page head, before anything is drawn, so a page never
// flashes the other colours. The first visit follows the device; a choice made with the switch is remembered.
// It also applies the folded side menu early, so the page does not jump.

(() => {
  const KEY = "scheduler-theme";
  const device = window.matchMedia("(prefers-color-scheme: dark)");
  const root = document.documentElement;
  let button = null;

  /** @returns {string|null} The remembered choice, "light" or "dark", or null. */
  function saved() {
    try {
      const value = localStorage.getItem(KEY);
      return value === "light" || value === "dark" ? value : null;
    } catch {
      return null;
    }
  }

  /**
   * Show the page in one theme.
   * @param {string} theme "light" or "dark".
   */
  function show(theme) {
    root.dataset.colourMode = theme;
    if (button) button.setAttribute("aria-checked", String(theme === "dark"));
  }

  try {
    if (localStorage.getItem("scheduler-menu") === "closed") root.dataset.sideMenu = "closed";
  } catch {
    // Storage unavailable: the menu starts open.
  }

  /**
   * Draw the sun or the moon on the switch.
   * @param {string} name "sun" or "moon".
   * @param {string} lines The path to draw.
   * @returns {SVGSVGElement} The drawing.
   */
  function drawing(name, lines) {
    const ns = "http://www.w3.org/2000/svg";
    const svg = document.createElementNS(ns, "svg");
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("aria-hidden", "true");
    svg.setAttribute("class", name);
    const path = document.createElementNS(ns, "path");
    path.setAttribute("d", lines);
    svg.append(path);
    return svg;
  }

  show(saved() || (device.matches ? "dark" : "light"));
  device.addEventListener("change", () => {
    if (!saved()) show(device.matches ? "dark" : "light");
  });

  document.addEventListener("DOMContentLoaded", () => {
    // Owner pages mount the switch in the page head; sign-in and sign-up mount it in their top bar.
    const head = document.querySelector("[data-theme-mount]") || document.querySelector(".main .head");
    if (!head) return;
    button = document.createElement("button");
    button.type = "button";
    button.className = "theme-switch";
    button.setAttribute("role", "switch");
    button.setAttribute("aria-label", "Dark theme");
    const knob = document.createElement("i");
    knob.setAttribute("aria-hidden", "true");
    button.append(
      knob,
      drawing(
        "sun",
        "M12 8a4 4 0 1 0 0 8a4 4 0 1 0 0-8M12 2v2M12 20v2M2 12h2M20 12h2M5 5l1.4 1.4M17.6 17.6L19 19M19 5l-1.4 1.4M6.4 17.6L5 19",
      ),
      drawing("moon", "M20 14.5A8.5 8.5 0 0 1 9.5 4a8.5 8.5 0 1 0 10.5 10.5z"),
    );
    button.addEventListener("click", () => {
      const theme = root.dataset.colourMode === "dark" ? "light" : "dark";
      show(theme);
      try {
        localStorage.setItem(KEY, theme);
      } catch {
        // Storage unavailable: the choice lasts until the page closes.
      }
    });
    head.insertBefore(button, head.children[1] || null);
    show(root.dataset.colourMode);
  });
})();
