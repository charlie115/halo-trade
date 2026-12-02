// The shadow books: research rules followed on Bitcoin and Ether with no orders, side by side from
// their own start (the 20-day breakout, the 30-day momentum). Each coin as its newest decision left it,
// the basket decision by decision, the closed trades, and what Injective's books cost against the
// costs the book assumes.

import { lab, errorText } from "./api.js";
import { colours, fit, MONO } from "./canvas.js";
import { clear, h, pill } from "./dom.js";
import * as m from "./model.js";

const REFRESH_MS = 60_000;
const REASONS = { stop: "Stop", exit_rule: "Exit rule", take_profit: "Take-profit" };

const RULE_NAMES = { breakout: "20-day breakout", momentum: "30-day momentum" };

function ruleSentence(cfg) {
  if (cfg.rule === "momentum")
    return `The ${cfg.lookback_days}-day momentum, long only: long while the day closes above its close ${cfg.lookback_days} days before, flat otherwise`;
  return `The ${cfg.entry_days}-day breakout, long only`;
}

export function mountShadow(root) {
  let destroyed = false;
  let data = null;
  let chosen = null; // the book on screen: the server's first until another is picked
  const canvas = h("canvas", { class: "lab-shadow-curve", "aria-label": "The basket's result at each decision, closed and open together" });
  const draw = () => data && !destroyed && drawCurve(canvas, data);
  window.addEventListener("resize", draw);
  clear(root, h("p", { class: "lab-note", text: "Loading the shadow book." }));

  async function load() {
    try {
      data = await lab.shadow(chosen);
    } catch (error) {
      if (!destroyed) clear(root, h("p", { class: "lab-error", role: "alert", text: errorText(error) }));
      return;
    }
    if (destroyed) return;
    chosen = data.name || chosen;
    render(root, data, canvas, (name) => {
      chosen = name;
      load();
    });
    draw();
  }
  load();
  const timer = setInterval(() => document.visibilityState === "visible" && load(), REFRESH_MS);
  return () => {
    destroyed = true;
    clearInterval(timer);
    window.removeEventListener("resize", draw);
  };
}

function switcher(data, pick) {
  const books = data.books || [];
  if (books.length < 2) return null;
  return h(
    "span",
    { class: "lab-seg", role: "group", "aria-label": "Book" },
    books.map((b) => h("button", { type: "button", "aria-pressed": String(b.name === data.name), text: RULE_NAMES[b.rule] || b.name, onclick: () => b.name !== data.name && pick(b.name) })),
  );
}

function render(root, data, canvas, pick) {
  if (!data.book) {
    const listed = (data.books || []).find((b) => b.name === data.name);
    clear(
      root,
      h("h1", { text: "Shadow book" }),
      switcher(data, pick),
      h("p", { class: "lab-lede", text: `Not started. The shadow service starts ${listed ? `the ${RULE_NAMES[listed.rule] || listed.name} book` : "a book"} at the first four-hour decision after it runs, and follows it on Bitcoin and Ether from then on, with no orders.` }),
    );
    return;
  }
  const cfg = data.book.config;
  const sleeve = Number(cfg.sleeve_usd);
  const capital = sleeve * cfg.coins.length;
  const closed = data.coins.reduce((sum, c) => sum + c.net_usd, 0);
  const open = data.coins.reduce((sum, c) => sum + (c.open_usd || 0), 0);
  const holding = data.coins.filter((c) => c.position).length;
  const last = Math.max(0, ...data.coins.map((c) => c.decided_ms));
  const atLast = data.coins.filter((c) => c.decided_ms === last).length;
  const costs = Object.fromEntries(data.costs.map((c) => [c.coin, c]));
  const assumedSide = Number(cfg.spread_bps) / 2;
  const days = Math.max(0, (Date.now() - data.book.start_ms) / m.DAY);
  const kpi = (label, value, cls) => h("div", { class: "lab-kpi" }, h("span", { text: label }), h("strong", { class: cls || null, text: value }));
  clear(
    root,
    h("div", { class: "lab-head" }, h("h1", { text: "Shadow book" }), pill(`${cfg.coins.length} coins, no orders`, "run")),
    switcher(data, pick),
    h("p", {
      class: "lab-meta",
      text: `${ruleSentence(cfg)}, decided every ${cfg.interval_s / 3600} hours since ${m.utcMinute(data.book.start_ms)} UTC (${days.toFixed(1)} days). Each coin has its own ${m.fixed(sleeve, 0)} USDC at ${Number(cfg.risk_per_trade) * 100}% risk a trade. Prices are Binance's perpetuals; costs are assumed at a ${cfg.spread_bps} bps spread and a ${Number(cfg.taker_fee) * 10000} bps fee, and Injective's own books are measured beside them.`,
    }),
    h(
      "div",
      { class: "lab-kpis lab-kpis-5" },
      kpi("Basket, closed and open", `${m.signed(closed + open)} USDC`, m.tone(closed + open)),
      kpi("Of the capital", `${m.signed(((closed + open) / capital) * 100)}%`, m.tone(closed + open)),
      kpi("Closed trades", String(data.trades.length)),
      kpi("Positions open", `${holding} of ${cfg.coins.length}`),
      kpi(`Newest decision, ${atLast} of ${cfg.coins.length} coins`, data.coins.length ? m.utcShort(last) : "–"),
    ),
    h("section", { class: "lab-panel" }, h("h2", null, "The basket at each decision ", h("small", { text: "USDC, closed and open" })), canvas),
    h(
      "section",
      { class: "lab-panel lab-tablewrap" },
      h("h2", null, "Coins ", h("small", { text: `Injective book over the last 7 days; assumed ${assumedSide} bps a side` })),
      h(
        "table",
        { class: "lab-list" },
        h(
          "thead",
          null,
          h("tr", null, ["Coin", "Position", "Since", "Entry", "Stop"].map((t) => h("th", { text: t })), ["Closed", "Open", "Trades"].map((t) => h("th", { class: "r", text: t })), h("th", { text: "Last decision" }), ["Spread", "1k a side", "10k a side"].map((t) => h("th", { class: "r", text: t }))),
        ),
        h(
          "tbody",
          null,
          [...data.coins].sort((a, b) => a.coin.localeCompare(b.coin)).map((c) => {
            const p = c.position;
            const book = costs[c.coin];
            const costCell = (v) => h("td", { class: `r mono ${v != null && v > assumedSide ? "loss" : ""}`, text: v == null ? "–" : `${m.fixed(v, 1)}` });
            return h(
              "tr",
              null,
              h("td", { class: "mono", text: c.coin }),
              h("td", null, p ? pill(p.side, p.side) : h("span", { class: "lab-note", text: "flat" })),
              h("td", { class: "mono", text: p ? m.utcShort(p.opened_ms) : "" }),
              h("td", { class: "mono", text: p ? m.price(p.entry_price) : "" }),
              h("td", { class: "mono", text: p ? m.price(p.stop_price) : "" }),
              h("td", { class: `r mono ${m.tone(c.net_usd)}`, text: m.signed(c.net_usd) }),
              h("td", { class: `r mono ${m.tone(c.open_usd)}`, text: c.open_usd == null ? "–" : m.signed(c.open_usd) }),
              h("td", { class: "r mono", text: String(c.trades) }),
              h("td", { text: `${m.utcShort(c.decided_ms)} ${c.signal && c.signal.action ? c.signal.action.toLowerCase().replace(/_/g, " ") : ""}` }),
              h("td", { class: "r mono", text: book ? m.fixed(book.spread_bps, 1) : "–" }),
              costCell(book && book.cost_1k_bps),
              costCell(book && book.cost_10k_bps),
            );
          }),
        ),
      ),
    ),
    h(
      "section",
      { class: "lab-panel lab-walk" },
      h("h2", { text: "Closed trades" }),
      data.trades.length
        ? h(
            "ul",
            { class: "lab-ticker lab-diffs" },
            [...data.trades].sort((a, b) => b.closed_ms - a.closed_ms).map((t) =>
              h("li", { class: t.pnl_usd >= 0 ? "win" : "loss" }, h("span", { class: "mono", text: m.utcShort(t.closed_ms) }), h("span", { text: `${t.coin} ${t.side}, ${m.price(t.entry)} → ${m.price(t.exit)}, ${REASONS[t.reason] || t.reason}: ${m.signed(t.pnl_usd)} USDC` })),
            ),
          )
        : h("p", { class: "lab-note", text: cfg.rule === "momentum" ? "None yet. The momentum book trades about thirty times a year a coin; most of its result comes from a few long trends." : "None yet. A breakout trade often lasts weeks; most of the book's result comes from a few of them." }),
    ),
    h("p", { class: "lab-footnote", text: "Every decision's replay is added, never changed: the book shows what the rule said at the time. A closed trade is kept from the first replay that closed it." }),
  );
}

function drawCurve(canvas, data) {
  const [ctx, w, hgt] = fit(canvas);
  const c = colours();
  const points = data.curve.map(([t, v]) => [t, v]);
  ctx.font = MONO;
  if (points.length < 2) {
    ctx.fillStyle = c.ink3;
    ctx.fillText(points.length ? "One decision so far." : "No decisions yet.", 12, 24);
    return;
  }
  const from = points[0][0];
  const to = points[points.length - 1][0];
  let lo = Math.min(0, ...points.map((p) => p[1]));
  let hi = Math.max(0, ...points.map((p) => p[1]));
  const span = hi - lo || 1;
  lo -= span * 0.1;
  hi += span * 0.1;
  const right = 66;
  const x = (t) => 8 + ((t - from) / (to - from || 1)) * (w - right - 8);
  const y = (v) => 10 + ((hi - v) / (hi - lo)) * (hgt - 26);
  ctx.textBaseline = "middle";
  for (const v of [lo + span * 0.1, 0, hi - span * 0.1]) {
    ctx.strokeStyle = v === 0 ? c.lineStrong : c.line;
    ctx.beginPath();
    ctx.moveTo(8, y(v));
    ctx.lineTo(w - right, y(v));
    ctx.stroke();
    ctx.fillStyle = c.ink3;
    ctx.textAlign = "left";
    ctx.fillText(m.signed(v), w - right + 6, y(v));
  }
  ctx.strokeStyle = c.halo;
  ctx.lineWidth = 1.6;
  ctx.beginPath();
  points.forEach(([t, v], i) => (i ? ctx.lineTo(x(t), y(v)) : ctx.moveTo(x(t), y(v))));
  ctx.stroke();
  ctx.fillStyle = c.ink3;
  ctx.textBaseline = "alphabetic";
  ctx.textAlign = "left";
  ctx.fillText(m.utcDay(from), 8, hgt - 2);
  ctx.textAlign = "right";
  ctx.fillText(m.utcDay(to), w - right, hgt - 2);
}
