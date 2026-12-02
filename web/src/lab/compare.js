// Two runs side by side: their figures, their equity curves on one time axis, month by month where
// both restarted on the same months, and the trades that differ when both kept their trades.

import { lab, errorText } from "./api.js";
import { colours, fit, MONO } from "./canvas.js";
import * as charts from "./charts.js";
import { clear, h } from "./dom.js";
import * as m from "./model.js";

const FIGURES = [
  ["Result, USDC", (s) => Number(s.net_usd), 2],
  ["Result, % of start", (s) => s.net_pct, 2],
  ["Trades", (s) => s.trades, 0],
  ["Win rate", (s) => (s.win_rate == null ? null : s.win_rate * 100), 1],
  ["Average R", (s) => s.avg_r, 2],
  ["Worst drawdown, %", (s) => -s.max_drawdown_pct, 1],
  ["Fees, USDC", (s) => -Number(s.fees_usd), 2],
  ["Funding, USDC", (s) => Number(s.funding_usd), 2],
  ["Longest losing streak", (s) => s.longest_losing_streak, 0],
  ["Months up", (s) => (s.periods ? s.periods_up : null), 0],
];

export function mountCompare(root, aId, bId) {
  let destroyed = false;
  if (!aId || !bId) {
    clear(
      root,
      h("h1", { text: "Compare two runs" }),
      h("p", { class: "lab-lede", text: "Open a study, go to its Runs, and pick two runs with Compare. Any two runs can be compared: two settings, two periods, or the same settings at higher costs." }),
    );
    return () => {};
  }
  const canvas = h("canvas", { class: "lab-compare-curve", "aria-label": "Both equity curves on one time axis" });
  clear(root, h("p", { class: "lab-note", text: "Loading both runs." }));
  let runs = null;
  const draw = () => runs && !destroyed && drawCurves(canvas, runs);
  window.addEventListener("resize", draw);
  (async () => {
    try {
      const [a, b] = await Promise.all([lab.run(aId), lab.run(bId)]);
      runs = [a.run, b.run];
      const kept = await Promise.all(runs.map((r) => (r.trades_kept ? lab.trades(r.id).then((x) => m.prepareTrades(x.trades)) : Promise.resolve(null))));
      if (destroyed) return;
      render(root, runs, kept, canvas);
      draw();
    } catch (error) {
      clear(root, h("p", { class: "lab-error", role: "alert", text: errorText(error) }));
    }
  })();
  return () => {
    destroyed = true;
    window.removeEventListener("resize", draw);
  };
}

function title(run) {
  return `Run ${run.id}: ${run.study_name}, ${run.role}${run.label && run.label !== run.role ? ` (${m.runLabel(run.label)})` : ""}`;
}

function render(root, [a, b], [ta, tb], canvas) {
  const keys = [...new Set([...Object.keys(flat(a.tuning)), ...Object.keys(flat(b.tuning))])].filter((k) => k !== "v");
  const changed = m.differences(b.tuning, a.tuning, keys);
  const rows = FIGURES.map(([label, read, places]) => {
    const va = read(a.summary);
    const vb = read(b.summary);
    const diff = va == null || vb == null ? null : vb - va;
    return h(
      "tr",
      null,
      h("th", { scope: "row", text: label }),
      h("td", { class: "r mono", text: va == null ? "–" : m.fixed(va, places) }),
      h("td", { class: "r mono", text: vb == null ? "–" : m.fixed(vb, places) }),
      h("td", { class: `r mono ${diff == null ? "" : m.tone(diff)}`, text: diff == null ? "–" : m.signed(diff, places) }),
    );
  });
  const sameMonths = a.segments && b.segments && a.segments.length === b.segments.length && a.segments.every((s, i) => s.from_ms === b.segments[i].from_ms);
  const monthly = sameMonths ? b.segments.map((s, i) => Number(s.net_usd) - Number(a.segments[i].net_usd)) : null;
  let trades = h("p", { class: "lab-note", text: "Trades are kept for replays and for the settings under test in a robustness study; at least one of these runs kept none." });
  if (ta && tb) {
    const diff = m.tradeDiff(ta, tb);
    const list = [
      ...diff.changed.map((x) => ({ t: x.a.opened_ms, text: `same entry, ${x.a.reason} ${m.signed(x.a.pnl)} against ${x.b.reason} ${m.signed(x.b.pnl)}` })),
      ...diff.onlyA.map((t) => ({ t: t.opened_ms, text: `only in A: ${t.side}, ${m.signed(t.pnl)}` })),
      ...diff.onlyB.map((t) => ({ t: t.opened_ms, text: `only in B: ${t.side}, ${m.signed(t.pnl)}` })),
    ].sort((x, y) => x.t - y.t);
    trades = h(
      "div",
      null,
      h("p", { text: `${diff.shared} trades opened at the same moment in both, ${diff.changed.length} of them ending differently. ${diff.onlyA.length} only in A, ${diff.onlyB.length} only in B.` }),
      list.length ? h("ul", { class: "lab-ticker lab-diffs" }, list.slice(0, 60).map((x) => h("li", null, h("span", { class: "mono", text: m.utcMinute(x.t) }), h("span", { text: x.text })))) : null,
      list.length > 60 ? h("p", { class: "lab-note", text: `And ${list.length - 60} more.` }) : null,
    );
  }
  clear(
    root,
    h("h1", { text: "Compare two runs" }),
    h(
      "dl",
      { class: "lab-pair" },
      h("div", { class: "a" }, h("dt", { text: "A" }), h("dd", { text: `${title(a)}, ${m.periodText(a.from_ms, a.to_ms)}.` })),
      h("div", { class: "b" }, h("dt", { text: "B" }), h("dd", { text: `${title(b)}, ${m.periodText(b.from_ms, b.to_ms)}.` })),
    ),
    h("p", { class: "lab-note", text: changed.length ? `B differs from A in: ${changed.join(", ")}.` : a.preset === b.preset ? "Same preset and settings; they differ in period, timing, costs or entries." : `Presets: A ${a.preset}, B ${b.preset}.` }),
    h(
      "div",
      { class: "lab-compare" },
      h("section", { class: "lab-panel" }, h("h2", null, "Equity ", h("small", { text: "A in ink, B in orange" })), canvas),
      h(
        "section",
        { class: "lab-panel" },
        h("h2", { text: "Figures" }),
        h("table", { class: "lab-figures" }, h("thead", null, h("tr", null, h("th", { text: "" }), h("th", { class: "r", text: "A" }), h("th", { class: "r", text: "B" }), h("th", { class: "r", text: "B − A" }))), h("tbody", null, rows)),
      ),
    ),
    monthly ? h("section", { class: "lab-panel lab-walk" }, h("h2", { text: "Month by month, B − A" }), charts.columns(monthly, { label: "B's result less A's, each month", titles: monthly.map((v, i) => `${m.utcDay(a.segments[i].from_ms)}: ${m.signed(v)} USDC`) })) : null,
    h("section", { class: "lab-panel lab-walk" }, h("h2", { text: "Trades" }), trades),
  );
}

function flat(tuning, prefix = "", out = {}) {
  for (const [k, v] of Object.entries(tuning || {})) {
    const key = prefix ? `${prefix}.${k}` : k;
    if (v && typeof v === "object") flat(v, key, out);
    else out[key] = v;
  }
  return out;
}

function drawCurves(canvas, runs) {
  const [ctx, w, hgt] = fit(canvas);
  const c = colours();
  const series = runs.map((r) => (r.curve || []).map(([t, v]) => [t, Number(v)]));
  const all = series.flat();
  if (!all.length) return;
  const from = Math.min(...all.map((p) => p[0]));
  const to = Math.max(...all.map((p) => p[0]));
  let lo = Math.min(...all.map((p) => p[1]));
  let hi = Math.max(...all.map((p) => p[1]));
  const span = hi - lo || 1;
  lo -= span * 0.08;
  hi += span * 0.08;
  const right = 66;
  const x = (t) => 8 + ((t - from) / (to - from || 1)) * (w - right - 8);
  const y = (v) => 10 + ((hi - v) / (hi - lo)) * (hgt - 26);
  ctx.font = MONO;
  ctx.textBaseline = "middle";
  for (let i = 0; i <= 3; i++) {
    const v = lo + ((hi - lo) * i) / 3;
    ctx.strokeStyle = c.line;
    ctx.beginPath();
    ctx.moveTo(8, y(v));
    ctx.lineTo(w - right, y(v));
    ctx.stroke();
    ctx.fillStyle = c.ink3;
    ctx.textAlign = "left";
    ctx.fillText(m.fixed(v), w - right + 6, y(v));
  }
  series.forEach((points, i) => {
    ctx.strokeStyle = i === 0 ? c.ink : c.halo;
    ctx.lineWidth = 1.6;
    ctx.beginPath();
    points.forEach(([t, v], j) => (j ? ctx.lineTo(x(t), y(v)) : ctx.moveTo(x(t), y(v))));
    ctx.stroke();
  });
  ctx.fillStyle = c.ink3;
  ctx.textBaseline = "alphabetic";
  ctx.textAlign = "left";
  ctx.fillText(m.utcDay(from), 8, hgt - 2);
  ctx.textAlign = "right";
  ctx.fillText(m.utcDay(to), w - right, hgt - 2);
}
