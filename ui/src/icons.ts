const svgNamespace = "http://www.w3.org/2000/svg";

const paths = {
  layers: [
    "m12 3 9 5-9 5-9-5 9-5Z", "m3 12 9 5 9-5", "m3 16 9 5 9-5",
  ],
  sun: ["M12 2v2m0 16v2M2 12h2m16 0h2M4.9 4.9l1.4 1.4m11.4 11.4 1.4 1.4m0-14.2-1.4 1.4M6.3 17.7l-1.4 1.4",
    "M16 12a4 4 0 1 1-8 0 4 4 0 0 1 8 0Z"],
  moon: ["M20.8 14.3A9 9 0 0 1 9.7 3.2a9 9 0 1 0 11.1 11.1Z"],
  arrowLeft: ["m12 5-7 7 7 7M5 12h14"],
  plusCircle: ["M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0Z", "M12 8v8m-4-4h8"],
  radio: [
    "M14 12a2 2 0 1 1-4 0 2 2 0 0 1 4 0Z", "M7.8 7.8a6 6 0 0 0 0 8.4m8.4-8.4a6 6 0 0 1 0 8.4",
    "M5 5a10 10 0 0 0 0 14M19 5a10 10 0 0 1 0 14",
  ],
  activity: ["M3 12h4l3-7 4 14 3-7h4"],
  play: ["M8 5.5v13l10-6.5-10-6.5Z"],
  bug: [
    "M8 8a4 4 0 0 1 8 0", "M8 4 6 2m10 2 2-2", "M6 10 3 8m15 2 3-2",
    "M6 14H3m15 0h3", "M7 18l-3 2m13-2 3 2", "M12 11v9",
    "M9 8h6a3 3 0 0 1 3 3v3a6 6 0 0 1-12 0v-3a3 3 0 0 1 3-3Z",
  ],
  rotateCw: ["M20 7v5h-5", "M20 12a8 8 0 1 0-2.3 5.7"],
  square: ["M7 7h10v10H7z"],
  terminal: ["m5 7 5 5-5 5m8 0h6"],
  externalLink: ["M13 5h6v6m0-6-8 8", "M10 5H6a1 1 0 0 0-1 1v12a1 1 0 0 0 1 1h12a1 1 0 0 0 1-1v-4"],
  copy: ["M8 9a1 1 0 0 1 1-1h9a1 1 0 0 1 1 1v9a1 1 0 0 1-1 1H9a1 1 0 0 1-1-1Z",
    "M15 8V6a1 1 0 0 0-1-1H6a1 1 0 0 0-1 1v8a1 1 0 0 0 1 1h2"],
  check: ["m5 12 4 4L19 6"],
  refresh: ["M20 4v5h-5M4 20v-5h5", "M20 9A8 8 0 0 0 6 7m-2 8a8 8 0 0 0 14 2"],
  folder: ["M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2Z"],
  search: ["M17 17l4 4", "M19 11a8 8 0 1 1-16 0 8 8 0 0 1 16 0Z"],
  globe: [
    "M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0Z", "M3 12h18",
    "M12 3c3.5 4.5 3.5 13.5 0 18-3.5-4.5-3.5-13.5 0-18Z",
  ],
  alertTriangle: ["m10.3 4.8-7.7 13a1.9 1.9 0 0 0 1.6 2.9h15.6a1.9 1.9 0 0 0 1.6-2.9l-7.7-13a2 2 0 0 0-3.4 0Z",
    "M12 9v4m0 3.5v.1"],
  sparkles: ["M12 2c0 6-2 8-8 8 6 0 8 2 8 8 0-6 2-8 8-8-6 0-8-2-8-8Z",
    "M5 14v6m-3-3h6m11-3v7m-3.5-3.5h7"],
  lock: ["M8 10V7a4 4 0 0 1 8 0v3", "M6 10h12a1 1 0 0 1 1 1v8a1 1 0 0 1-1 1H6a1 1 0 0 1-1-1v-8a1 1 0 0 1 1-1Z", "M12 14v2"],
  maximize: ["M8 4H4v4m12-4h4v4M4 16v4h4m12-4v4h-4"],
  minimize: ["M4 8h4V4m12 4h-4V4M8 20v-4H4m12 4v-4h4"],
  x: ["m6 6 12 12M18 6 6 18"],
  chevronDown: ["m6 9 6 6 6-6"],
} satisfies Record<string, string[]>;

export type IconName = keyof typeof paths;

export function createIcon(name: IconName, className?: string): SVGSVGElement {
  const svg = document.createElementNS(svgNamespace, "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("width", "16");
  svg.setAttribute("height", "16");
  svg.setAttribute("fill", "none");
  svg.setAttribute("stroke", "currentColor");
  svg.setAttribute("stroke-width", "1.85");
  svg.setAttribute("stroke-linecap", "round");
  svg.setAttribute("stroke-linejoin", "round");
  svg.setAttribute("aria-hidden", "true");
  svg.setAttribute("focusable", "false");
  svg.setAttribute("class", className ? "icon " + className : "icon");

  for (const data of paths[name]) {
    const path = document.createElementNS(svgNamespace, "path");
    path.setAttribute("d", data);
    svg.append(path);
  }
  return svg;
}
