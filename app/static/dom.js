const SVG = new Set(["svg", "path", "line", "circle", "text", "rect"]);

/**
 * Build an element. Children are always added as text nodes or elements, never
 * as HTML, so a hostile API cannot inject markup through its field names.
 */
export function h(tag, props = {}, ...children) {
  const el = SVG.has(tag)
    ? document.createElementNS("http://www.w3.org/2000/svg", tag)
    : document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (value === null || value === undefined || value === false) continue;
    if (key.startsWith("on")) el.addEventListener(key.slice(2), value);
    else el.setAttribute(key, value === true ? "" : value);
  }
  el.append(...children.flat(Infinity).filter((c) => c !== null && c !== undefined && c !== false));
  return el;
}

let timer;
export function toast(message) {
  const box = document.getElementById("toast");
  box.textContent = message;
  clearTimeout(timer);
  timer = setTimeout(() => (box.textContent = ""), 4000);
}

export function ago(iso) {
  if (!iso) return "never";
  const seconds = Math.max(0, (Date.now() - new Date(iso)) / 1000);
  if (seconds < 45) return "just now";
  if (seconds < 3600) return `${Math.max(1, Math.round(seconds / 60))} min ago`;
  if (seconds < 86400) return `${Math.round(seconds / 3600)} h ago`;
  return new Date(iso).toLocaleDateString();
}
