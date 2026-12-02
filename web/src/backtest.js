// The backtest panel: a replay of a preset's rules with one set of settings over past prices.
// Rules only: the agent's own judgement is not in it, and the panel says so every time.
import { ApiError } from "./api.js";
import { shape } from "./chart.js";
import { createReplay } from "./replay.js";
import { frameAt, replayFrames } from "./replay-frames.js";

const DAYS = [7, 30, 90];
const DEFAULT_DAYS = 30;
const REASONS = { take_profit: "Take-profit", stop: "Stop-loss", exit_rule: "Exit rule", end: "Still open at the end" };
const BLOCKS = {
  COOLDOWN: "rest after a loss",
  DAILY_LOSS_LIMIT: "daily loss limit",
  SIZE_TOO_SMALL: "size too small after the limits",
  TP_TOO_CLOSE: "target too close to cover costs",
  DRAWDOWN_LIMIT: "overall loss limit",
  OVER_CAP: "balance over the trading limit",
};
const ERRORS = {
  RATE_LIMITED: "Too many tests in a minute. Try again shortly.",
  BACKTEST_UNAVAILABLE: "Past prices cannot be read right now. Try again in a few minutes.",
  BAD_TUNING: "These settings are not on the menus.",
  BAD_PRESET: "Choose a strategy first.",
  NETWORK: "The server could not be reached.",
};

function node(tag, className, text) {
  const made = document.createElement(tag);
  if (className) made.className = className;
  if (text !== undefined) made.textContent = text;
  return made;
}

const MINUS = "−";
// No sign on what rounds to zero: "0.00", not "+0.00".
const signed = (value, digits = 2) => {
  const sign = Math.sign(Math.round(value * 10 ** digits));
  return `${sign < 0 ? MINUS : sign > 0 ? "+" : ""}${Math.abs(value).toFixed(digits)}`;
};
const tone = (value) => {
  const sign = Math.sign(Math.round(value * 100));
  return sign > 0 ? "gain" : sign < 0 ? "loss" : "";
};
const when = (ms) => new Date(ms).toLocaleString("en-GB", { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit", timeZone: "UTC" });
const price = (value) => Number(value).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });

/** The size a replay starts from: what the wallet has, kept inside the range the server takes. */
export function replayEquity(value) {
  const number = Number(value);
  const size = Number.isFinite(number) && number > 0 ? number : 100;
  return Math.min(400, Math.max(50, size)).toFixed(2);
}

const known = (value) => value !== null && value !== undefined && Number.isFinite(Number(value));

function stat(label, value, tone, kind) {
  const box = node("div", kind ? `bt-stat ${kind}` : "bt-stat");
  const dd = node("dd", tone || "");
  dd.append(value);
  const dt = node("dt");
  dt.append(label); // words, or a word with its definition
  box.append(dt, dd);
  return box;
}

// The one sentence a beginner needs before the figures: did the rules beat just holding BTC?
function verdictLine(pct, held) {
  const pair = `${signed(held, 1)}% against ${signed(pct, 1)}%`;
  if (Math.abs(held - pct) < 0.05) return `About the same as just holding BTC: ${signed(pct, 1)}%.`;
  return held > pct ? `Holding BTC would have made more: ${pair}.` : `The rules did better than holding BTC: ${signed(pct, 1)}% against ${signed(held, 1)}%.`;
}

// How many trades, and how they ended: a trade still open when the test ran out is marked to its
// last price, so it is told apart rather than counted as a win.
function tradeFigure(summary, trades) {
  const total = Number(summary.trades) || 0;
  if (!total) return "0";
  const open = Number((summary.by_reason || {}).end) || 0;
  const last = trades[trades.length - 1];
  const openWon = open && last && last.reason === "end" && Number(last.pnl_usd) > 0 ? 1 : 0;
  const closed = total - open;
  const won = (Number(summary.wins) || 0) - openWon;
  const figure = node("span", "", String(total));
  figure.append(node("span", "bt-sub", `${won} of ${closed} closed in profit${open ? `, ${open} still open at the end` : ""}`));
  return figure;
}

// A word with a definition, as on the rest of the page.
function defined(word, id) {
  const button = node("button", "term", word);
  button.type = "button";
  button.setAttribute("popovertarget", id);
  return button;
}

// A percent, with what it is in USDC on a small line under it: the strategy and holding BTC are
// compared the same way, percent to percent.
function percentFigure(pct, usdc) {
  const figure = node("span", "", `${signed(pct, 1)}%`);
  figure.append(node("span", "bt-sub", usdc));
  return figure;
}

function curve(points, net) {
  const values = points.map(([, value]) => Number(value));
  const times = points.map(([ms]) => ms);
  const width = 320;
  const height = 64;
  // Never zoomed in past 2% of where it started either way, so a small move draws small.
  const low = Math.min(...values, values[0] * 0.98);
  const high = Math.max(...values, values[0] * 1.02);
  const span = high - low;
  const first = times[0];
  const length = Math.max(1, times[times.length - 1] - first);
  const x = (ms) => (((ms - first) / length) * width).toFixed(1);
  const y = (value) => (height - 3 - ((value - low) / span) * (height - 6)).toFixed(1);
  const svg = shape("svg", {
    class: `bt-svg ${net < 0 ? "equity-down" : net > 0 ? "equity-up" : "equity-flat"}`,
    viewBox: `0 0 ${width} ${height}`,
    preserveAspectRatio: "none",
    role: "img",
    "aria-label": `Account value from ${values[0].toFixed(2)} to ${values[values.length - 1].toFixed(2)} USDC`,
  });
  // Steps, not a slope: the value only changes when a trade closes.
  const line = points.map(([ms, value], index) => (index ? `${x(ms)},${y(Number(points[index - 1][1]))} ` : "") + `${x(ms)},${y(Number(value))}`).join(" ");
  svg.append(shape("line", { class: "equity-base", x1: 0, x2: width, y1: y(values[0]), y2: y(values[0]), "vector-effect": "non-scaling-stroke" }));
  svg.append(shape("polyline", { class: "equity-line", points: line, "vector-effect": "non-scaling-stroke" }));
  return svg;
}

function tradeRow(trade) {
  const row = node("li", "bt-trade");
  const pnl = Number(trade.pnl_usd);
  const side = node("span", "trade-side", `${trade.side === "long" ? "Long" : "Short"}`);
  side.dataset.side = trade.side;
  row.append(
    node("time", "", when(trade.opened_ms)),
    side,
    node("span", "bt-path", `${price(trade.entry_price)} to ${price(trade.exit_price)}`),
    node("span", "trade-reason", REASONS[trade.reason] || trade.reason),
    node("span", `trade-result ${tone(pnl)}`.trim(), `${signed(pnl)} USDC`),
  );
  return row;
}

// Basis points as a percent a beginner can read: 0.5 bps is 0.005%.
const pct = (bps) => `${Number((Number(bps) / 100).toPrecision(2))}%`;

function costs(a) {
  if (a.taker_fee_bps === undefined) return "";
  const fee = `a ${pct(a.taker_fee_bps)} fee per trade`;
  if (a.costs === "measured" && a.book) {
    return `Costs: ${fee}, the buy–sell price gap and size costs measured on Injective's live market, and funding fees.`;
  }
  return `Costs: ${fee}, a ${pct(a.spread_bps)} buy–sell gap, ${pct(a.slippage_bps)} for worse fills, and funding fees.`;
}

function assumptions(result) {
  const a = result.assumptions || {};
  const parts = [
    "It takes every trade the rules allow.",
    a.prices ? `Prices from ${a.prices}.` : "",
    a.exits === "1-minute bars" ? "Stop-losses and take-profits are checked every minute." : "",
    a.exits === "15-minute bars" ? "Stop-losses and take-profits are checked every 15 minutes; if both are hit in the same 15 minutes, the stop-loss counts." : "",
    costs(a),
    a.event_risk === false ? "The news check has no past record, so it was skipped." : "",
    a.fomc_calendar === false ? "The Fed calendar was not available, so that check was skipped." : "",
    result.summary && result.summary.stopped_ms
      ? `The account hit its overall loss limit on ${when(result.summary.stopped_ms)} UTC, so the rest of the period was not tested.`
      : "",
  ];
  return parts.filter(Boolean).join(" ");
}

/**
 * Builds the panel inside `root`. `request()` says what to replay ({preset, tuning, equity}) or null
 * when there is nothing to replay yet. `run(payload)` returns the result. `intro` is an optional line.
 * With `replay`, a result that brings its bars is played back on them above the numbers.
 */
// `primary`: whether Run is the screen's one orange button. In setup it is not: Start agent is.
export function createBacktest(root, { request, run, intro, replay = false, primary = true }) {
  let days = DEFAULT_DAYS;
  let shownKey = null;
  let busy = false;
  let failed = null; // {key, text} for the last run that did not finish
  const results = new Map();
  let player = null; // the replay of the result shown, when there is one

  const head = node("div", "bt-controls");
  const group = node("div", "segmented bt-days");
  group.setAttribute("role", "group");
  group.setAttribute("aria-label", "Test period");
  const dayButtons = DAYS.map((count) => {
    const button = node("button", "", `${count} days`);
    button.type = "button";
    button.dataset.days = String(count);
    button.addEventListener("click", () => {
      days = count;
      paint();
    });
    return button;
  });
  group.append(...dayButtons);
  const go = node("button", primary ? "primary bt-run" : "bt-run", "Run backtest");
  go.type = "button";
  head.append(group, go);
  const status = node("p", "step-note small bt-status");
  status.setAttribute("role", "status");
  const body = node("div", "bt-result");
  body.hidden = true;
  const waiting = node("div", "skeleton bt-skeleton");
  waiting.setAttribute("aria-hidden", "true");
  waiting.hidden = true;
  const tiles = node("div", "sk-tiles");
  tiles.append(...Array.from({ length: 5 }, () => node("span", "sk sk-tile")));
  waiting.append(...(replay ? [node("span", "sk bt-sk-chart")] : []), tiles);
  if (intro) root.append(node("p", "bt-intro", intro));
  root.append(head, status, waiting, body);

  const keyOf = (payload) => (payload ? JSON.stringify([payload.preset, payload.tuning || null, payload.equity, days]) : null);

  function show(result) {
    if (player) player.destroy();
    player = null;
    const summary = result.summary;
    const net = Number(summary.net_usd);
    const start = Number(result.start_equity);
    // The worst drop on the line the replay draws, an open trade counted at each bar's close, so the
    // replay's "so far" ends on this same figure. Without the bars, the closed trades', and it says so.
    const frames = replayFrames(result);
    const worst = frames ? frameAt(frames, frames.rows.length - 1).worst * 100 : summary.max_drawdown_pct;
    const held = summary.hold_btc_pct === null || summary.hold_btc_pct === undefined ? null : Number(summary.hold_btc_pct);
    const pct = known(summary.net_pct) ? Number(summary.net_pct) : start > 0 ? (net / start) * 100 : null;
    const stats = node("dl", "bt-stats");
    stats.append(
      stat("Result", pct === null ? `${signed(net)} USDC` : percentFigure(pct, `${signed(net)} USDC`), tone(net), "bt-compare"),
      stat("If you just held BTC", held === null ? "Unavailable" : percentFigure(held, `≈ ${signed((start * held) / 100)} USDC`), held === null ? "" : tone(held), "bt-compare"),
      stat("Trades", tradeFigure(summary, result.trades || [])),
      stat(frames ? defined("Worst drop", "def-drop") : "Worst drop, closed trades", `${worst.toFixed(1)}%`),
    );
    const verdict = pct === null || held === null ? null : node("p", "bt-verdict", verdictLine(pct, held));
    // Said where the numbers are, not only in the folded method: a good result here is not a promise.
    const caveat = node("p", "bt-caveat", "Without the AI's judgement or the news. Past results do not predict future ones.");
    const parts = [...(verdict ? [verdict] : []), stats, caveat];
    const stage = replay && Array.isArray(result.bars) && result.bars.length > 2 ? node("div", "bt-replay") : null;
    if (stage) parts.unshift(stage);
    else if (result.curve && result.curve.length > 1) {
      const holder = node("div", "bt-curve");
      holder.append(curve(result.curve, net));
      parts.push(holder);
    }
    const reasons = Object.entries(summary.by_reason || {}).filter(([, count]) => count > 0);
    if (reasons.length) parts.push(node("p", "bt-line", `How they ended: ${reasons.map(([reason, count]) => `${REASONS[reason] || reason} ${count}`).join(", ")}.`));
    const refused = Object.entries(result.blocked || {}).filter(([, count]) => count > 0);
    if (refused.length) {
      parts.push(node("p", "bt-line", `Trades the safety limits blocked: ${refused.map(([code, count]) => `${count} for ${BLOCKS[code] || code.toLowerCase()}`).join(", ")}.`));
    }
    if (result.trades && result.trades.length) {
      const list = node("details", "bt-trades");
      const label = node("summary", "", `All ${result.trades.length} trades`);
      const rows = node("ol", "bt-list");
      rows.append(...[...result.trades].reverse().map(tradeRow));
      list.append(label, rows);
      parts.push(list);
    } else {
      parts.push(node("p", "bt-line", "The rules found no entry in this period."));
    }
    const span = `${when(result.from_ms)} to ${when(result.to_ms)} UTC, starting from ${Number(result.start_equity).toFixed(2)} USDC.`;
    // How the test was run, folded: most readers want the result, not the method.
    const method = node("details", "bt-method");
    const drop = frames ? " The worst drop is the largest fall of the account's value from a high, with an open trade valued at each bar's close." : "";
    method.append(node("summary", "", "How this test works"), node("p", "bt-note", `${span} ${assumptions(result)}${drop}`));
    if (result.data && result.data.version) method.title = `Data version ${result.data.version}`;
    parts.push(method);
    body.replaceChildren(...parts);
    body.hidden = false;
    if (stage) player = createReplay(stage, result);
    if (stage && !player) stage.remove();
    root.replay = player; // read by the browser tests: where the replay stands
  }

  function paint() {
    const payload = request();
    const key = keyOf(payload);
    dayButtons.forEach((button) => button.setAttribute("aria-pressed", String(Number(button.dataset.days) === days)));
    go.disabled = busy || !payload;
    go.textContent = busy ? "Running" : "Run backtest";
    const ready = key && results.get(key);
    // Once its result is showing, running it again is not the page's main act: the button steps down.
    go.classList.toggle("primary", primary && !ready);
    if (ready) {
      if (shownKey !== key) show(ready);
      shownKey = key;
    }
    body.classList.toggle("is-stale", Boolean(shownKey) && !ready);
    waiting.hidden = !busy || Boolean(shownKey);
    if (busy) status.textContent = `Testing ${days} days of past prices…`;
    else if (failed && failed.key === key) status.textContent = failed.text;
    else if (!payload) status.textContent = "Choose a strategy to test it.";
    else if (shownKey && !ready) status.textContent = "Settings or period changed. Run it again.";
    else status.textContent = "";
  }

  const tried = new Set(); // keys run once on their own, so a failure is not retried in a loop

  async function start() {
    const payload = request();
    if (!payload || busy) return;
    const key = keyOf(payload);
    busy = true;
    failed = null;
    paint();
    try {
      results.set(key, await run({ ...payload, days }));
    } catch (error) {
      failed = { key, text: ERRORS[error instanceof ApiError ? error.code : "NETWORK"] || "The backtest did not finish. Try again." };
    } finally {
      busy = false;
      paint();
    }
  }

  go.addEventListener("click", start);

  // A page that is only for this panel runs it when opened, once per set of settings: nobody has to
  // find the button to see a first result.
  function runOnce() {
    const key = keyOf(request());
    if (!key || busy || results.has(key) || tried.has(key)) return;
    tried.add(key);
    start();
  }

  paint();
  return { refresh: paint, runOnce };
}
