// Small SVG pieces the page draws itself: the position's ladder, and the candle folding the example
// account and a server with only hourly candles use. The price chart is pricechart.js.
// Built from DOM calls only: every label is text, and the page's CSP allows no inline style.

const NS = "http://www.w3.org/2000/svg";

export function shape(tag, attributes = {}, text) {
  const made = document.createElementNS(NS, tag);
  Object.entries(attributes).forEach(([name, value]) => made.setAttribute(name, value));
  if (text !== undefined) made.textContent = text;
  return made;
}

/** Folds candles into longer ones, on UTC boundaries. Rows are [openMs, open, high, low, close, volume?]. */
export function aggregate(candles, periodMs) {
  const folded = [];
  candles.forEach(([open, o, h, l, c, v]) => {
    const bucket = Math.floor(open / periodMs) * periodMs;
    const last = folded[folded.length - 1];
    if (last && last[0] === bucket) {
      last[2] = Math.max(last[2], h);
      last[3] = Math.min(last[3], l);
      last[4] = c;
      if (v !== undefined) last[5] = (last[5] || 0) + v;
    } else {
      folded.push(v === undefined ? [bucket, o, h, l, c] : [bucket, o, h, l, c, v]);
    }
  });
  return folded;
}

// Where the price sits between the stop and the target. Left is always the stop, whichever the side.
// About how wide one character of the bar's 13px labels is, to keep two labels apart.
const CHAR_PX = 7.4;
const LABEL_GAP = 8;

export function drawLadder(holder, { stop, entry, take, mark, label, format = (value) => String(value) }) {
  const width = holder.clientWidth;
  holder.replaceChildren();
  if (!width || stop === null) return;
  const height = 52;
  const bar = 28;
  const inset = 8;
  const far = take === null ? entry + (entry - stop) * 2 : take;
  const at = (price) => inset + Math.max(0, Math.min(1, (price - stop) / (far - stop))) * (width - inset * 2);
  const svg = shape("svg", { class: "ladder-svg", width, height, viewBox: `0 0 ${width} ${height}`, "aria-hidden": "true" });
  // The ends name their prices, a ruler for the bar: the stop-loss left, the take-profit right. The
  // price now sits over its dot; an end it would cover gives way (the tiles under the bar say it too).
  const wide = (text) => String(text).length * CHAR_PX;
  const ends = [format(stop), take === null ? "No take-profit" : format(take)];
  let left = true;
  let right = true;
  if (label) {
    const half = wide(label) / 2;
    const x = Math.max(half, Math.min(width - half, at(mark)));
    left = x - half > wide(ends[0]) + LABEL_GAP;
    right = x + half < width - wide(ends[1]) - LABEL_GAP;
    svg.append(shape("text", { class: "ladder-now", x, y: 11, "text-anchor": "middle" }, label));
  }
  if (left) svg.append(shape("text", { class: "ladder-end", x: 0, y: 11 }, ends[0]));
  if (right) svg.append(shape("text", { class: "ladder-end", x: width, y: 11, "text-anchor": "end" }, ends[1]));
  svg.append(shape("line", { class: "ladder-risk", x1: at(stop), x2: at(entry), y1: bar, y2: bar }));
  svg.append(shape("line", { class: take === null ? "ladder-open" : "ladder-reward", x1: at(entry), x2: at(far), y1: bar, y2: bar }));
  // The entry as a tick under the bar, so it never crosses the price dot sitting on it, named under it.
  svg.append(shape("line", { class: "ladder-entry", x1: at(entry), x2: at(entry), y1: bar + 4, y2: bar + 10 }));
  const entryHalf = wide("Entry") / 2;
  svg.append(shape("text", { class: "ladder-entry-label", x: Math.max(entryHalf, Math.min(width - entryHalf, at(entry))), y: bar + 22, "text-anchor": "middle" }, "Entry"));
  svg.append(shape("circle", { class: "ladder-mark", cx: at(mark), cy: bar, r: 4 }));
  holder.append(svg);
}
