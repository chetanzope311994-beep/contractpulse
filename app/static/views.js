import { ago, h } from "./dom.js";

const STATES = {
  learning: ["…", "Learning"],
  healthy: ["✓", "Matches contract"],
  safe: ["+", "Safe change"],
  risky: ["!", "Risky change"],
  breaking: ["✕", "Breaking change"],
  down: ["✕", "Not responding"],
};
const SEVERITY = { safe: "Safe", risky: "Risky", breaking: "Breaking" };

export function stateBadge(monitor) {
  if (!monitor.enabled) return h("span", { class: "state", "data-icon": "‖" }, "Paused");
  const [icon, label] = STATES[monitor.state];
  const progress = monitor.state === "learning" ? ` ${monitor.samples_learned}/${monitor.learning_checks}` : "";
  return h("span", { class: `state ${monitor.state}`, "data-icon": icon }, label + progress);
}

export function severityBadge(severity) {
  return h("span", { class: `state ${severity}`, "data-icon": STATES[severity][0] }, SEVERITY[severity]);
}

export function driftRow(drift) {
  const seen = drift.times_seen > 1 ? `seen ${drift.times_seen} times` : "seen once";
  return h("li", { class: "drift" },
    severityBadge(drift.severity),
    h("span", { class: "what" }, drift.message),
    h("span", { class: "when" }, `${ago(drift.last_seen_at)}, ${seen}`),
    (drift.before || drift.after) && h("div", { class: "delta" },
      drift.before && h("code", {}, drift.before),
      drift.before && drift.after && h("span", { "aria-label": "became" }, "→"),
      drift.after && h("code", {}, drift.after)));
}

const joinPath = (path, key) =>
  /^[\w*-]+$/.test(key) ? (path ? `${path}.${key}` : key) : `${path}["${key}"]`;

/** Draw the contract as a tree and flag the fields that have open changes. */
export function shapeTree(shape, drifts) {
  const flags = new Map(drifts.map((d) => [d.path, d]));

  function node(name, item, path, optional) {
    const types = item.types.join(" | ") + (item.format ? ` (${item.format})` : "");
    const drift = flags.get(path);
    const children = [
      ...Object.entries(item.props).map(([key, field]) =>
        node(key === "*" ? "{any key}" : key, field.shape, joinPath(path, key), !field.required)),
      item.items && node("each item", item.items, `${path}[]`, false),
    ].filter(Boolean);
    return h("li", {},
      h("div", {},
        name, " ", h("span", { class: "type" }, types + (optional ? ", optional" : "")),
        drift && [" ", h("span", { class: `flag ${drift.severity}` }, `← ${SEVERITY[drift.severity].toLowerCase()}`)]),
      children.length > 0 && h("ul", {}, children));
  }
  return h("ul", { class: "tree" }, node("response", shape, "", false));
}

const NICE = [1, 2, 2.5, 5, 10];
function niceMax(value) {
  const unit = 10 ** Math.floor(Math.log10(Math.max(value, 1)));
  return NICE.find((n) => n * unit >= value) * unit;
}

/** Response time, oldest to newest. Failed checks leave a gap in the line. */
export function latencyChart(checks) {
  const points = [...checks].reverse();
  const good = points.filter((p) => p.ok && p.latency_ms !== null);
  if (good.length < 2) return h("p", { class: "muted" }, "The chart appears after two successful checks.");

  const box = h("div", { class: "chart" });
  function draw() {
    const width = box.clientWidth, height = 150, left = 52, right = 10, top = 10, bottom = 8;
    if (!width) return;
    const max = niceMax(Math.max(...good.map((p) => p.latency_ms)));
    const x = (i) => left + (i / (points.length - 1)) * (width - left - right);
    const y = (ms) => height - bottom - (ms / max) * (height - top - bottom);
    let path = "", pen = "M";
    points.forEach((p, i) => {
      if (!p.ok) return void (pen = "M");
      path += `${pen}${x(i)},${y(p.latency_ms)}`;
      pen = "L";
    });

    const hair = h("line", { class: "hair", y1: top, y2: height - bottom, visibility: "hidden" });
    const dot = h("circle", { class: "dot", r: 5, visibility: "hidden" });
    const tip = h("div", { class: "tip", hidden: true });
    const svg = h("svg", { viewBox: `0 0 ${width} ${height}`, role: "img",
      "aria-label": `Response time over the last ${points.length} checks. The table below has every value.` },
    [0, max / 2, max].map((ms) => [
      h("line", { class: "grid", x1: left, x2: width - right, y1: y(ms), y2: y(ms) }),
      h("text", { x: left - 8, y: y(ms) + 4, "text-anchor": "end" }, `${ms} ms`)]),
    h("path", { class: "line", d: path }), hair, dot);

    const hide = () => {
      hair.setAttribute("visibility", "hidden");
      dot.setAttribute("visibility", "hidden");
      tip.hidden = true;
    };
    svg.addEventListener("pointerleave", hide);
    svg.addEventListener("pointermove", (event) => {
      const at = event.clientX - svg.getBoundingClientRect().left;
      const ratio = (at - left) / (width - left - right);
      const i = Math.min(points.length - 1, Math.max(0, Math.round(ratio * (points.length - 1))));
      const p = points[i];
      hair.setAttribute("x1", x(i));
      hair.setAttribute("x2", x(i));
      hair.setAttribute("visibility", "visible");
      dot.setAttribute("visibility", p.ok ? "visible" : "hidden");
      if (p.ok) {
        dot.setAttribute("cx", x(i));
        dot.setAttribute("cy", y(p.latency_ms));
      }
      tip.textContent = `${p.ok ? `${p.latency_ms} ms` : "failed"}, ${new Date(p.created_at).toLocaleTimeString()}`;
      tip.hidden = false;
      const half = tip.offsetWidth / 2;
      tip.style.left = `${Math.min(width - half, Math.max(half, x(i)))}px`;
    });
    box.replaceChildren(svg, tip);
  }
  new ResizeObserver(draw).observe(box);
  return box;
}

export function checksTable(checks) {
  return h("div", { class: "scroll" }, h("table", {},
    h("thead", {}, h("tr", {}, ["Time", "Result", "Status", "Response time", "Changes"].map((t) => h("th", { scope: "col" }, t)))),
    h("tbody", {}, checks.map((c) => h("tr", {},
      h("td", {}, new Date(c.created_at).toLocaleString()),
      h("td", {}, c.ok ? "OK" : c.error),
      h("td", {}, c.status_code ?? "None"),
      h("td", {}, c.latency_ms === null ? "None" : `${c.latency_ms} ms`),
      h("td", {}, String(c.changes)))))));
}
