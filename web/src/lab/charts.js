// Small SVG charts for the sweep, the checks and the comparison. Colours come from classes in
// lab.css, so both themes apply and no style attribute is needed.

import { s } from "./dom.js";
import * as m from "./model.js";

// Bars up from zero for gains and down for losses, one per value, left to right.
export function columns(values, { height = 84, label = "", highlight = -1, titles = [] } = {}) {
  const width = 300;
  const top = 6;
  const bottom = 6;
  const hi = Math.max(0, ...values);
  const lo = Math.min(0, ...values);
  const span = hi - lo || 1;
  const y = (v) => top + ((hi - v) / span) * (height - top - bottom);
  const step = width / Math.max(1, values.length);
  const bar = Math.max(1, step * 0.72);
  return s(
    "svg",
    { viewBox: `0 0 ${width} ${height}`, class: "lab-chart lab-cols", role: "img", "aria-label": label, preserveAspectRatio: "none" },
    s("line", { x1: 0, x2: width, y1: y(0), y2: y(0), class: "axis" }),
    values.map((v, i) =>
      s(
        "rect",
        { x: i * step + (step - bar) / 2, y: Math.min(y(v), y(0)), width: bar, height: Math.max(0.5, Math.abs(y(v) - y(0))), class: `${v >= 0 ? "pos" : "neg"}${i === highlight ? " hi" : ""}` },
        titles[i] ? s("title", null, titles[i]) : null,
      ),
    ),
  );
}

// Labelled horizontal bars around a zero line, for a handful of results.
export function bars(rows, { label = "" } = {}) {
  const width = 300;
  const rowH = 20;
  const labelW = 118;
  const valueW = 62;
  const plot = width - labelW - valueW;
  const scale = Math.max(1e-9, ...rows.map((r) => Math.abs(r.value)));
  const zero = labelW + plot / 2;
  const height = rows.length * rowH + 4;
  return s(
    "svg",
    { viewBox: `0 0 ${width} ${height}`, class: "lab-chart lab-bars", role: "img", "aria-label": label },
    s("line", { x1: zero, x2: zero, y1: 0, y2: height, class: "axis" }),
    rows.map((r, i) => {
      const w = (Math.abs(r.value) / scale) * (plot / 2);
      const y = i * rowH + 4;
      return s(
        "g",
        null,
        s("text", { x: 0, y: y + 11, class: "label" }, r.label),
        s("rect", { x: r.value >= 0 ? zero : zero - w, y, width: Math.max(0.5, w), height: 12, rx: 2, class: `${r.value >= 0 ? "pos" : "neg"}${r.strong ? " hi" : ""}` }),
        s("text", { x: width, y: y + 11, class: `value ${m.tone(r.value)}`, "text-anchor": "end" }, m.signed(r.value)),
      );
    }),
  );
}

// The spread of reshuffled outcomes: 5-95% and 25-75% bands and the middle, against zero.
export function fan(quantiles, { label = "" } = {}) {
  const q = ["0.05", "0.25", "0.5", "0.75", "0.95"].map((k) => Number(quantiles[k]));
  const lo = Math.min(q[0], 0) - 5;
  const hi = Math.max(q[4], 0) + 5;
  const x = (v) => 8 + ((v - lo) / (hi - lo)) * 284;
  return s(
    "svg",
    { viewBox: "0 0 300 84", class: "lab-chart lab-fan", role: "img", "aria-label": label },
    s("line", { x1: x(0), x2: x(0), y1: 8, y2: 64, class: "axis dashed" }),
    s("rect", { x: x(q[0]), y: 32, width: Math.max(1, x(q[4]) - x(q[0])), height: 12, rx: 3, class: "band wide" }),
    s("rect", { x: x(q[1]), y: 28, width: Math.max(1, x(q[3]) - x(q[1])), height: 20, rx: 3, class: "band" }),
    s("line", { x1: x(q[2]), x2: x(q[2]), y1: 24, y2: 52, class: "mid" }),
    s("text", { x: x(q[0]), y: 62, "text-anchor": "middle", class: "label" }, `${m.signed(q[0], 0)}%`),
    s("text", { x: x(q[2]), y: 18, "text-anchor": "middle", class: "value" }, `${m.signed(q[2], 0)}%`),
    s("text", { x: x(q[4]), y: 62, "text-anchor": "middle", class: "label" }, `${m.signed(q[4], 0)}%`),
    s("text", { x: x(0), y: 80, "text-anchor": "middle", class: "label" }, "0"),
  );
}

// Each random-entry run as a dot, the run under test as a bar, the pass line as a tick.
export function strip(values, base, bar, { label = "" } = {}) {
  const all = [...values, base, bar, 0].filter((v) => Number.isFinite(v));
  const lo = Math.min(...all);
  const hi = Math.max(...all);
  const span = hi - lo || 1;
  const x = (v) => 10 + ((v - lo) / span) * 280;
  return s(
    "svg",
    { viewBox: "0 0 300 70", class: "lab-chart lab-strip", role: "img", "aria-label": label },
    s("line", { x1: x(0), x2: x(0), y1: 8, y2: 50, class: "axis dashed" }),
    values.map((v) => s("circle", { cx: x(v), cy: 30, r: 3.5, class: "dot" })),
    Number.isFinite(bar) ? s("line", { x1: x(bar), x2: x(bar), y1: 16, y2: 44, class: "tick" }) : null,
    s("line", { x1: x(base), x2: x(base), y1: 10, y2: 50, class: "mid" }),
    s("text", { x: x(base), y: 64, "text-anchor": "middle", class: "value" }, "under test"),
    s("text", { x: x(0), y: 8, "text-anchor": "middle", class: "label" }, "0"),
  );
}

// A share against its pass line, e.g. the chance a choice was luck against 10%.
export function meter(value, line, { label = "" } = {}) {
  const x = (v) => 8 + Math.min(1, Math.max(0, v)) * 284;
  return s(
    "svg",
    { viewBox: "0 0 300 44", class: "lab-chart lab-meter", role: "img", "aria-label": label },
    s("rect", { x: 8, y: 14, width: 284, height: 10, rx: 3, class: "track" }),
    s("rect", { x: 8, y: 14, width: Math.max(1, x(value) - 8), height: 10, rx: 3, class: value < line ? "pos" : "neg" }),
    s("line", { x1: x(line), x2: x(line), y1: 8, y2: 30, class: "tick" }),
    s("text", { x: x(line), y: 42, "text-anchor": "middle", class: "label" }, `${Math.round(line * 100)}%`),
  );
}
