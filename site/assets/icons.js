// The menu's line icons and the Scheduler mark, drawn as SVG elements so the page needs no image requests
// and no HTML text.

const SVG = "http://www.w3.org/2000/svg";

/** Each icon is a list of [element, attributes] on a 24 by 24 grid. */
const SHAPES = {
  today: [
    ["circle", { cx: 12, cy: 12, r: 4 }],
    [
      "path",
      { d: "M12 2v2M12 20v2M2 12h2M20 12h2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M19.1 4.9l-1.4 1.4M6.3 17.7l-1.4 1.4" },
    ],
  ],
  bookings: [
    ["rect", { x: 3, y: 5, width: 18, height: 16, rx: 3 }],
    ["path", { d: "M8 3v4M16 3v4M3 10h18M9 15l2 2 4-4" }],
  ],
  customers: [
    ["rect", { x: 4, y: 3, width: 16, height: 18, rx: 3 }],
    ["circle", { cx: 12, cy: 10, r: 3 }],
    ["path", { d: "M7.5 18c.8-2.5 2.5-3.5 4.5-3.5s3.7 1 4.5 3.5" }],
  ],
  services: [["path", { d: "M9 6h11M9 12h11M9 18h11M4 6h.01M4 12h.01M4 18h.01" }]],
  hours: [
    ["circle", { cx: 12, cy: 12, r: 9 }],
    ["path", { d: "M12 7v5l3.5 2" }],
  ],
  look: [
    ["rect", { x: 3, y: 4, width: 18, height: 16, rx: 3 }],
    ["path", { d: "M3 9h18M9 9v11" }],
  ],
  payments: [
    ["rect", { x: 3, y: 6, width: 18, height: 13, rx: 3 }],
    ["path", { d: "M3 10.5h18M7 15h3" }],
  ],
  insights: [["path", { d: "M4 20h16M7 17v-6M12 17V5M17 17V9" }]],
  team: [
    ["circle", { cx: 9, cy: 8, r: 3.5 }],
    ["path", { d: "M3 20c.7-3.6 3-5.5 6-5.5s5.3 1.9 6 5.5M16 5a3.5 3.5 0 0 1 0 6.5M18 15c1.7.8 2.7 2.5 3 5" }],
  ],
  settings: [
    ["path", { d: "M4 7h9M17 7h3M4 17h3M11 17h9" }],
    ["circle", { cx: 15, cy: 7, r: 2 }],
    ["circle", { cx: 9, cy: 17, r: 2 }],
  ],
  account: [
    ["circle", { cx: 12, cy: 12, r: 9 }],
    ["circle", { cx: 12, cy: 10, r: 3 }],
    ["path", { d: "M6.5 18.5c1.2-2.3 3.2-3.3 5.5-3.3s4.3 1 5.5 3.3" }],
  ],
  plan: [
    ["path", { d: "M6 3h12v18l-3-2-3 2-3-2-3 2z" }],
    ["path", { d: "M9 8h6M9 12h6" }],
  ],
  signout: [["path", { d: "M10 4H6a2 2 0 0 0-2 2v12a2 2 0 0 0 2 2h4M15 8l4 4-4 4M19 12H9" }]],
  more: [["path", { d: "M5 12h.01M12 12h.01M19 12h.01" }]],
  collapse: [
    ["rect", { x: 3, y: 4, width: 18, height: 16, rx: 3 }],
    ["path", { d: "M9 4v16M16 9l-3 3 3 3" }],
  ],
  mark: [
    ["rect", { width: 24, height: 24, rx: 7 }],
    ["path", { d: "M6 8h12M6 12h8M6 16h10" }],
  ],
};

/**
 * Draw one icon. It is decoration: the text beside it names the thing.
 * @param {string} name A key of SHAPES.
 * @returns {SVGSVGElement} The icon.
 */
export function icon(name) {
  const svg = document.createElementNS(SVG, "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("aria-hidden", "true");
  svg.setAttribute("class", name === "mark" ? "mark" : "ico");
  for (const [tag, attributes] of SHAPES[name]) {
    const shape = document.createElementNS(SVG, tag);
    for (const [key, value] of Object.entries(attributes)) shape.setAttribute(key, String(value));
    svg.append(shape);
  }
  return svg;
}
