// The example account behind /demo. Its trades, results and headlines are made up, and the page
// says so. Given the real market's hourly candles (the server's usual ones), its trades are placed on
// those prices and the chart is the real one; without them it draws a made-up path of its own.
// Built around the current time, so the chart always ends now. Loaded only on that page.

import { aggregate } from "./chart.js";
import { settingsLine } from "./chat-demo.js";
import { ema } from "./indicators.js";

const HOUR = 3_600_000;
const QUARTER = 15 * 60_000;
const FIVE = 5 * 60_000;
const MINUTE = 60_000;
const FINE_HOURS = 240; // how far back the 15-minute candles go
const CHECK_EVERY = 15 * 60_000;
// The newest check is always this far behind the clock, so nothing on the page is in the future.
const CHECKED_AGO = 6 * 60_000;
const ATR = 0.004;
const RISK_USD = 2;

// The example's lessons, each drawn from one of its own trades so the side, the day and the result
// agree with the Chart page: a target reached, a stop hit, a loss cut early.
function exampleLessons(trades) {
  const lesson = (trade, text) => trade && {
    lesson: text,
    side: trade.side,
    trend: trade.side === "long" ? "up" : "down",
    r: Math.round((Number(trade.pnl_usd) / RISK_USD) * 100) / 100,
    pnl_usd: trade.pnl_usd,
    closed_ms: trade.closed_ms,
  };
  const won = trades.find((trade) => trade.close_reason === "take_profit");
  const stopped = trades.find((trade) => trade.close_reason === "stop");
  const cut = trades.find((trade) => trade.close_reason === "close" && Number(trade.pnl_usd) < 0);
  return [
    lesson(won, `${won && won.side === "short" ? "Shorts" : "Longs"} with the 4-hour trend behind them reached the target more often than those against it.`),
    lesson(stopped, `A ${stopped ? stopped.side : "trade"} into a flat market was stopped quickly. Wait for the range to break first.`),
    lesson(cut, "Closing when the hourly trend turned cut the loss to a fraction of the planned risk."),
  ].filter(Boolean);
}
const REAL_HOURS = 172; // the hours of real history the example needs: trades go back 150, the result 170
const REAL_FIRST_ENTRY = 150; // hours ago
const REAL_LAST_EXIT = 14; // hours ago: every past trade is closed by then, so the last half day is the open one's
const REAL_LONGEST = 16; // hours a past trade may run before the agent closes it
const REAL_GAPS = [5, 8, 4, 7, 6, 9, 5]; // hours between one trade's exit and the next entry, in turn

// The Trend strategy's settings and the menus they are chosen from, in the shape the server sends.
// The example's chat proposes changes from these menus, the same way a real agent does.
const TUNING = {
  defaults: {
    v: 1,
    direction: "both",
    stop_atr: 2,
    take_profit_atr: 3,
    extend_target: true,
    checks: { higher_timeframe: { on: true }, fomc: { on: true, hours: 6 }, funding: { on: false, bps: 5 } },
    interval_s: 900,
    risk: { per_trade: "0.01", leverage: "2", daily_loss: "0.06" },
  },
  options: {
    direction: ["both", "long", "short"],
    stop_atr: [1.5, 2, 3],
    take_profit_atr: [2, 3, 4],
    extend_target: true,
    checks: { higher_timeframe: { toggle: true }, fomc: { toggle: true, hours: [3, 6, 12, 24] }, funding: { toggle: true, bps: [2, 5, 10] } },
    interval_s: [900, 1800, 3600, 14400],
    risk: { per_trade: ["0.005", "0.01", "0.02", "0.03"], leverage: ["1", "2"], daily_loss: ["0.02", "0.03", "0.04", "0.06"] },
  },
};

// One repeatable path: a climb, a slide, a base and a second climb.
const DRIFT = [
  [40, 0.0009],
  [32, -0.0011],
  [36, 0.0002],
  [30, 0.0013],
  [14, -0.0006],
  [20, 0.0008],
];

// What came before that path, newest stretch first, so the longer charts have ninety days to show.
const PAST = [
  [120, 0.0004],
  [200, -0.0005],
  [260, 0.0006],
  [180, -0.0002],
  [240, 0.0005],
  [300, -0.0006],
  [220, 0.0001],
  [240, 0.0007],
  [228, -0.0003],
];

function random(seed) {
  let value = seed;
  return () => {
    value = (value + 0x6d2b79f5) | 0;
    let t = Math.imul(value ^ (value >>> 15), 1 | value);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

function buildCandles(now) {
  const next = random(20261109);
  const current = now - (now % HOUR);
  const total = DRIFT.reduce((sum, [hours]) => sum + hours, 0);
  const candles = [];
  let price = 70840;
  let index = 0;
  DRIFT.forEach(([hours, drift]) => {
    for (let hour = 0; hour < hours; hour += 1) {
      const open = price;
      const close = open * (1 + drift + (next() - 0.5) * 0.0052);
      const reach = open * (0.0007 + next() * 0.0022);
      const high = Math.max(open, close) + reach;
      const low = Math.min(open, close) - open * (0.0007 + next() * 0.0022);
      candles.push([current - (total - 1 - index) * HOUR, open, high, low, close]);
      price = close;
      index += 1;
    }
  });
  return candles;
}

// Walks backwards from the first candle of the path, so the path itself never changes.
function buildPast(first) {
  const next = random(20260811);
  const rows = [];
  let [time, close] = first;
  PAST.forEach(([hours, drift]) => {
    for (let hour = 0; hour < hours; hour += 1) {
      time -= HOUR;
      const open = close / (1 + drift + (next() - 0.5) * 0.0052);
      const high = Math.max(open, close) + open * (0.0007 + next() * 0.0022);
      const low = Math.min(open, close) - open * (0.0007 + next() * 0.0022);
      rows.push([time, open, high, low, close]);
      close = open;
    }
  });
  return rows.reverse();
}

// Busier hours trade more.
function withVolume(rows) {
  const next = random(20261110);
  return rows.map(([time, open, high, low, close]) => [time, open, high, low, close, 380 + ((high - low) / open) * 260_000 * (0.55 + next() * 0.9)]);
}

// Cuts one candle into `parts` shorter ones that fold back into exactly the same candle.
// `pins` are [part, price]: a price that part has to reach, because a trade happened there.
function split(candle, parts, span, next, pins = []) {
  const [time, open, high, low, close, volume] = candle;
  if (parts === 1) return [candle];
  const closes = [];
  for (let part = 1; part < parts; part += 1) {
    const along = open + ((close - open) * part) / parts;
    closes.push(Math.min(high, Math.max(low, along + (next() - 0.5) * (high - low) * 0.9)));
  }
  closes.push(close);
  const top = Math.floor(next() * parts);
  let bottom = Math.floor(next() * parts);
  if (bottom === top) bottom = (top + 1) % parts;
  const weights = closes.map(() => 0.5 + next());
  const weight = weights.reduce((sum, value) => sum + value, 0);
  return closes.map((end, part) => {
    const begin = part === 0 ? open : closes[part - 1];
    let up = Math.max(begin, end);
    let down = Math.min(begin, end);
    up = part === top ? high : up + next() * (high - up) * 0.5;
    down = part === bottom ? low : down - next() * (down - low) * 0.5;
    pins.forEach(([where, price]) => {
      if (where !== part) return;
      up = Math.max(up, Math.min(high, price));
      down = Math.min(down, Math.max(low, price));
    });
    return [time + part * span, begin, up, down, end, (volume * weights[part]) / weight];
  });
}

// The same history at each candle length the chart offers. The hourly path is the source: the
// 15-minute candles are cut from it and the longer ones are folded from it, so they all agree.
function buildSets(path, now, pins, mark) {
  const hourly = withVolume([...buildPast(path[0]), ...path]);
  const current = now - (now % HOUR);
  const next = random(20261111);
  const fine = hourly.slice(-FINE_HOURS).flatMap((candle) => {
    // The hour that is still running only has the quarters that have started.
    const parts = candle[0] === current ? Math.floor((now - current) / QUARTER) + 1 : 4;
    return split(candle, parts, QUARTER, next, pins.get(candle[0]));
  });
  // Five- and one-minute candles for the last two days and twelve hours, cut from the quarters the
  // same way. The bar still open has only the parts that have started.
  const cut = (rows, keep, span, parts) => rows.slice(-keep).flatMap((candle) => {
    const count = candle[0] + parts * span > now ? Math.max(1, Math.min(parts, Math.floor((now - candle[0]) / span) + 1)) : parts;
    return split(candle, count, span, next);
  });
  const fives = cut(fine, 48 * 4, FIVE, 3);
  const ones = cut(fives, 12 * 12, MINUTE, 5);
  const whole = (period) => {
    const folded = aggregate(hourly, period);
    return hourly[0][0] % period ? folded.slice(1) : folded; // the first one may be cut short
  };
  const body = (rows, period, extra = {}) => ({
    ok: true,
    period_ms: period,
    candles: rows.map(([t, o, h, l, c, v]) => [t, o.toFixed(1), h.toFixed(1), l.toFixed(1), c.toFixed(1), v.toFixed(2)]),
    mark,
    as_of_ms: now,
    ...extra,
  });
  const sets = { "1m": body(ones, MINUTE), "5m": body(fives, FIVE), "15m": body(fine, QUARTER), "1h": body(hourly, HOUR), "4h": body(whole(4 * HOUR), 4 * HOUR), "1d": body(whole(24 * HOUR), 24 * HOUR) };
  // The same path as Injective's own chart draws a thin market: some hours have no trade, so they
  // are flat at the last close with no volume, and the volume is a small fraction of the deep market's.
  const pick = random(888);
  const quietHours = new Set(hourly.slice(0, -6).filter((candle) => !pins.has(candle[0]) && pick() < 0.2).map((candle) => candle[0]));
  const thin = (rows, hourOf) => {
    let last = null;
    return rows.map(([t, o, h, l, c, v]) => {
      const row = quietHours.has(hourOf(t)) && last !== null ? [t, last, last, last, last, 0] : [t, o, h, l, c, v * 0.004];
      last = row[4];
      return row;
    });
  };
  const quietHourly = thin(hourly, (t) => t);
  const quietWhole = (period) => {
    const folded = aggregate(quietHourly, period);
    return quietHourly[0][0] % period ? folded.slice(1) : folded;
  };
  const native = { source: "example-injective" };
  const injective = {
    "1m": body(thin(ones, (t) => t - (t % HOUR)), MINUTE, native),
    "5m": body(thin(fives, (t) => t - (t % HOUR)), FIVE, native),
    "15m": body(thin(fine, (t) => t - (t % HOUR)), QUARTER, native),
    "1h": body(quietHourly, HOUR, native),
    "4h": body(quietWhole(4 * HOUR), 4 * HOUR, native),
    "1d": body(quietWhole(24 * HOUR), 24 * HOUR, native),
  };
  return { sets, injective };
}

const round = (value) => Math.round(value * 10) / 10;
const checks = (rows) => rows.map(([id, ok, value]) => ({ id, ok, value }));

const MARKET_THEN = { bias: "bullish", event_risk: "none", funding_avg_bps: 0.8, fear_greed: 62 };

function seen(candle, extra = {}) {
  return { mark: round(candle[4]), trend: "up", atr_pct: 0.4, ret_1h_pct: 0.21, ret_4h_pct: 0.58, ret_24h_pct: 1.34, volatility: 1.06, funding_bps: 0.6, ...extra };
}

// Walks the path from the entry until the stop or the target is touched, or the agent cuts it.
function playOut(candles, plan, atr = ATR) {
  const { ago, side, cutAgo = null } = plan;
  const first = candles.length - 1 - ago;
  const entry = candles[first][4];
  const sign = side === "long" ? 1 : -1;
  const stop = entry * (1 - sign * atr * 2);
  const take = entry * (1 + sign * atr * 3);
  for (let index = first + 1; index < candles.length; index += 1) {
    const [, , high, low, close] = candles[index];
    const closedAgo = candles.length - 1 - index;
    const stopped = side === "long" ? low <= stop : high >= stop;
    const reached = side === "long" ? high >= take : low <= take;
    if (stopped) return { entry, stop, take, exit: stop, closedAgo, reason: "stop" };
    if (reached) return { entry, stop, take, exit: take, closedAgo, reason: "take_profit" };
    if (cutAgo !== null && closedAgo <= cutAgo) return { entry, stop, take, exit: close, closedAgo, reason: "close" };
  }
  return null;
}

const ENTRY_REASONS = {
  long: "The hourly and 4-hour trends agree and funding is not crowded.",
  short: "The hourly trend has turned down and the 4-hour agrees.",
};
const WRONG_IF = { long: "An hourly close back under the 20 EMA.", short: "An hourly close back above the 20 EMA." };
const HOLD_LINES = {
  long: ["The hourly trend still points up and the stop has room.", "Trend is intact. Funding is not crowded.", "Nothing has changed the case for this long.", "Holding. The pullback stayed above the entry."],
  short: ["The hourly trend still points down and the stop has room.", "Trend is intact. Funding is not crowded.", "Nothing has changed the case for this short.", "Holding. The bounce stayed below the entry."],
};

// The real hourly candles, oldest first and the running hour last, when they can carry the example:
// enough of them, one an hour with no gap, and ending in this hour by the viewer's own clock.
export function realHistory(market, now) {
  if (!market || !Array.isArray(market.hourly)) return null;
  const rows = market.hourly.filter((row) => (row.length === 5 || row.length === 6) && row.every(Number.isFinite));
  if (rows.length < REAL_HOURS || rows.length !== market.hourly.length) return null;
  if (rows[rows.length - 1][0] !== now - (now % HOUR)) return null;
  for (let index = 1; index < rows.length; index += 1) if (rows[index][0] - rows[index - 1][0] !== HOUR) return null;
  return rows;
}

// How far the price moves in an hour, as a share of it: the stops and targets are this many apart.
function hourlyRange(candles) {
  const closed = candles.slice(-49, -1);
  const share = closed.reduce((sum, [, , high, low, close]) => sum + (high - low) / close, 0) / closed.length;
  return Math.min(0.012, Math.max(0.002, share));
}

// The side the Trend strategy would take: with the price against its 20-hour average.
function trendSide(closes, average, index) {
  return average[index] === null || closes[index] >= average[index] ? "long" : "short";
}

// Past trades on real hours, one at a time and oldest first, then returned newest first like the
// made-up plan: each enters with the trend and ends at its stop, its target, or the agent's close.
function realPlan(candles, atr) {
  const closes = candles.map((row) => row[4]);
  const average = ema(closes, 20);
  const rows = [];
  let ago = REAL_FIRST_ENTRY;
  for (let turn = 0; ago > REAL_LAST_EXIT + 4; turn += 1) {
    const side = trendSide(closes, average, candles.length - 1 - ago);
    const cutAgo = Math.max(REAL_LAST_EXIT, ago - REAL_LONGEST);
    const played = playOut(candles, { ago, side, cutAgo }, atr);
    if (!played) break;
    rows.push({ ago, side, cutAgo, ...played });
    ago = played.closedAgo - REAL_GAPS[turn % REAL_GAPS.length];
  }
  return rows.reverse();
}

// The open position on real hours: the oldest entry in the last six hours whose stop and target the
// price has not reached since, so the position the page shows could still be open.
function realOpen(candles, atr) {
  const closes = candles.map((row) => row[4]);
  const average = ema(closes, 20);
  const plan = (ago, widen) => {
    const index = candles.length - 1 - ago;
    const side = trendSide(closes, average, index);
    const sign = side === "long" ? 1 : -1;
    const entry = round(closes[index]);
    const stop = round(entry * (1 - sign * atr * 2 * widen));
    const take = round(entry * (1 + sign * atr * 3 * widen));
    const reached = candles.slice(index + 1).some(([, , high, low]) => (side === "long" ? low <= stop || high >= take : high >= stop || low <= take));
    return { ago, side, entry, stop, take, reached };
  };
  for (const ago of [6, 5, 4, 3, 2, 1]) {
    const open = plan(ago, 1);
    if (!open.reached) return open;
  }
  return plan(1, 2); // a fast hour: the same entry with lines twice as far
}

export function demoData(now, market = null) {
  const real = realHistory(market, now);
  const candles = real || buildCandles(now);
  const hoursAgo = (hours) => candles[candles.length - 1 - hours];
  const at = (hours, minutes = 45) => hoursAgo(hours)[0] + minutes * 60_000;
  const lastClose = candles[candles.length - 1][4];
  const atr = real ? hourlyRange(candles) : ATR;
  const closes = candles.map((row) => row[4]);
  const average = ema(closes, 20);
  const quarters = real && Array.isArray(market.quarters) ? market.quarters : [];

  // Newest first. Hours ago; what happens next comes from the path above.
  const madeUpPlan = [
    { ago: 33, side: "short" },
    { ago: 40, side: "short" },
    { ago: 54, side: "long" },
    { ago: 66, side: "long" },
    { ago: 76, side: "long", cutAgo: 72 },
    { ago: 92, side: "long" },
    { ago: 110, side: "short" },
    { ago: 130, side: "long" },
    { ago: 142, side: "long" },
  ];
  const played = real ? realPlan(candles, atr) : madeUpPlan.map((row) => ({ ...row, ...playOut(candles, row) }));
  // When a trade closed: on the real market, inside the 15 minutes where the price reached its stop or
  // target, or near the end of the hour the agent closed it in. On the made-up path, at 25 past.
  const exitMs = (row) => {
    const hour = hoursAgo(row.closedAgo)[0];
    if (!real) return at(row.closedAgo, 25);
    if (row.reason === "close") return hour + 52 * MINUTE;
    const quarter = quarters.find(([open, , high, low]) => open >= hour && open < hour + HOUR && low <= row.exit && row.exit <= high);
    return quarter ? quarter[0] + 7 * MINUTE : hour + 25 * MINUTE;
  };
  const trades = played.map((row) => {
    const distance = Math.abs(row.entry - row.stop);
    const move = row.side === "long" ? row.exit - row.entry : row.entry - row.exit;
    const size = RISK_USD / distance;
    return {
      side: row.side,
      quantity: size.toFixed(4),
      entry_price: round(row.entry).toFixed(1),
      exit_price: round(row.exit).toFixed(1),
      pnl_usd: (move * size).toFixed(2),
      close_reason: row.reason,
      closed_by: row.reason === "close" ? "agent" : null,
      opened_ms: at(row.ago),
      closed_ms: exitMs(row),
      tx_hash: null,
    };
  });

  const start = 200;
  const realised = trades.reduce((sum, trade) => sum + Number(trade.pnl_usd), 0);

  // The open position: with the trend, a few hours in.
  const open = real ? realOpen(candles, atr) : { ago: 5, side: "long", entry: round(hoursAgo(5)[4]) };
  const { side: openSide, entry } = open;
  const openSign = openSide === "long" ? 1 : -1;
  const stop = open.stop ?? round(entry * (1 - ATR * 2));
  const take = open.take ?? round(entry * (1 + ATR * 3));
  const quantity = RISK_USD / Math.abs(entry - stop);
  const unrealized = (lastClose - entry) * quantity * openSign;
  const equity = start + realised + unrealized;

  let running = start;
  const points = [[candles[candles.length - 170][0], start]];
  [...trades].reverse().forEach((trade) => {
    running += Number(trade.pnl_usd);
    points.push([trade.closed_ms, running]);
  });
  points.push([now - open.ago * HOUR, running], [now, equity]);

  const lined = (side) => checks([
    ["trend", true, side === "long" ? "up" : "down"],
    ["higher_timeframe", true, side === "long" ? "up" : "down"],
    ["event_risk", true, "none"],
    ["fomc", true, 142],
    ["funding", true, side === "long" ? 0.8 : -0.3],
  ]);
  const setupFor = (side, ready = true) => ({ side, ready, checks: lined(side), stop_atr: 2, take_profit_atr: 3, exit_signal: false });
  // A hold's checklist follows the trend it reports: a short held in a downtrend shows "1h trend down".
  const flatSetup = { side: null, ready: false, checks: checks([["trend", false, "flat"], ["higher_timeframe", null, null], ["event_risk", true, "none"], ["fomc", true, 142], ["funding", true, 0.4]]), stop_atr: null, take_profit_atr: null, exit_signal: null };
  const holdSetup = (trend) => (trend === "flat" ? flatSetup : setupFor(trend === "down" ? "short" : "long", false));
  const held = (hours, reason, trend = "up", created = at(hours)) => ({
    created_ms: created,
    outcome: "hold",
    side: null,
    reason,
    code: null,
    trigger: "schedule",
    snapshot: { seen: seen(hoursAgo(hours), { trend }), chose: { action: "hold" }, server: {}, market: MARKET_THEN, setup: holdSetup(trend) },
  });
  const opened = (trade, row) => ({
    created_ms: trade.opened_ms,
    outcome: "entered",
    side: trade.side,
    reason: ENTRY_REASONS[trade.side],
    code: null,
    trigger: "schedule",
    snapshot: {
      seen: seen(hoursAgo(row.ago), { trend: trade.side === "long" ? "up" : "down" }),
      chose: { action: "enter", side: trade.side, stop_atr: 2, take_profit_atr: 3 },
      server: { quantity: trade.quantity, entry_price: trade.entry_price, stop_price: round(row.stop).toFixed(1), take_profit_price: round(row.take).toFixed(1), worst_loss_usd: RISK_USD.toFixed(2), tx_hashes: [] },
      market: MARKET_THEN,
      looked: ["candles_summary", "derivatives", "similar_trades"],
      recalled: [{ side: trade.side, r: 1.5, pnl_usd: (1.5 * RISK_USD).toFixed(2), matched: ["side", "trend"], age_days: 2.4 }],
      counter: WRONG_IF[trade.side],
      setup: setupFor(trade.side),
    },
  });

  // Closed by the agent: because the hour's close crossed the average against it, or because it ran long.
  const closeReason = (row) => {
    const index = candles.length - 1 - row.closedAgo;
    const turned = !real || trendSide(closes, average, index) !== row.side;
    return turned ? "The hourly trend turned against the position, so it was closed." : "It had run most of a day without reaching either line, so it was closed.";
  };
  const pastEntries = played.flatMap((row, index) => {
    const rows = [];
    if (row.reason === "close") {
      rows.push({
        created_ms: trades[index].closed_ms,
        outcome: "closed",
        side: row.side,
        reason: closeReason(row),
        code: null,
        trigger: "price_move",
        snapshot: { seen: seen(hoursAgo(row.closedAgo), { trend: "down" }), chose: { action: "close" }, server: {}, market: { ...MARKET_THEN, bias: "mixed" } },
      });
    }
    rows.push(opened(trades[index], row));
    return rows;
  });

  const openRow = {
    created_ms: at(open.ago),
    outcome: "entered",
    side: openSide,
    reason: ENTRY_REASONS[openSide],
    code: null,
    trigger: "schedule",
    snapshot: {
      seen: seen(hoursAgo(open.ago), { trend: openSide === "long" ? "up" : "down" }),
      chose: { action: "enter", side: openSide, stop_atr: 2, take_profit_atr: 3 },
      server: { quantity: quantity.toFixed(4), entry_price: entry.toFixed(1), stop_price: stop.toFixed(1), take_profit_price: take.toFixed(1), worst_loss_usd: RISK_USD.toFixed(2), tx_hashes: [] },
      market: MARKET_THEN,
      looked: ["candles_summary", "derivatives", "similar_trades"],
      recalled: [
        { side: openSide, r: 1.5, pnl_usd: (1.5 * RISK_USD).toFixed(2), matched: ["side", "trend"], age_days: 2.4 },
        { side: openSide, r: -0.34, pnl_usd: (-0.34 * RISK_USD).toFixed(2), matched: ["side", "trend", "funding"], age_days: 1.7 },
      ],
      counter: WRONG_IF[openSide],
      setup: setupFor(openSide),
    },
  };

  const refused = {
    created_ms: at(9, 30),
    outcome: "rejected",
    side: "short",
    reason: "Momentum has turned down over the last hour.",
    code: "SETUP_NOT_MET",
    trigger: "price_move",
    snapshot: {
      seen: seen(hoursAgo(9), { trend: "flat", ret_1h_pct: -0.44 }),
      chose: { action: "enter", side: "short", stop_atr: 2, take_profit_atr: 3 },
      server: {},
      market: { ...MARKET_THEN, bias: "mixed" },
      setup: { side: null, ready: false, checks: checks([["trend", false, "flat"], ["higher_timeframe", null, null], ["event_risk", true, "none"], ["fomc", true, 146], ["funding", true, 0.4]]), stop_atr: null, take_profit_atr: null, exit_signal: null },
    },
  };

  const trend = openSide === "long" ? "up" : "down";
  const holding = [0, 1, 2, 3]
    .filter((hours) => hours === 0 || hours < open.ago)
    .map((hours) => held(hours, HOLD_LINES[openSide][hours], trend, hours === 0 ? now - CHECKED_AGO : at(hours)));
  const decisions = [
    ...holding,
    openRow,
    refused,
    held(10, "The hourly trend has not turned yet.", "flat"),
    held(11, "The trend is flat, so there is no trade to take.", "flat"),
    held(13, "Flat trend and a thin book. Waiting.", "flat"),
    ...pastEntries,
  ];

  const wins = trades.filter((trade) => Number(trade.pnl_usd) > 0).length;
  // What the trades taught, by side: on the real market from the trades above, on the made-up path as written.
  const playbook = real
    ? ["long", "short"]
        .map((side) => trades.filter((trade) => trade.side === side))
        .filter((rows) => rows.length)
        .map((rows) => ({
          side: rows[0].side,
          trend: rows[0].side === "long" ? "up" : "down",
          trades: rows.length,
          win_rate: rows.filter((trade) => Number(trade.pnl_usd) > 0).length / rows.length,
          avg_r: Math.round((rows.reduce((sum, trade) => sum + Number(trade.pnl_usd), 0) / rows.length / RISK_USD) * 100) / 100,
          avg_pnl_usd: (rows.reduce((sum, trade) => sum + Number(trade.pnl_usd), 0) / rows.length).toFixed(2),
        }))
    : [
        { side: "long", trend: "up", trades: 6, win_rate: 0.5, avg_r: 0.36, avg_pnl_usd: (0.36 * RISK_USD).toFixed(2) },
        { side: "short", trend: "down", trades: 3, win_rate: 0.67, avg_r: 0.67, avg_pnl_usd: (0.67 * RISK_USD).toFixed(2) },
      ];
  const dayChange = lastClose / candles[candles.length - 25][4] - 1;
  const bias = !real ? MARKET_THEN.bias : dayChange > 0.005 ? "bullish" : dayChange < -0.005 ? "bearish" : "mixed";

  // Where a trade closed or was refused inside its hour, so the 15-minute candle there reaches it.
  const pins = new Map();
  const pin = (ms, price) => {
    const hour = ms - (ms % HOUR);
    pins.set(hour, [...(pins.get(hour) || []), [Math.floor((ms - hour) / QUARTER), price]]);
  };
  played.forEach((row) => pin(at(row.closedAgo, 25), row.exit));
  pin(refused.created_ms, hoursAgo(9)[4]);
  // On the real market the chart is the server's own candles; the made-up path has its own at every length.
  const { sets: candleSets, injective: injectiveSets } = real ? { sets: { ...market.sets }, injective: {} } : buildSets(candles, now, pins, lastClose.toFixed(1));

  return {
    eth: "0x7a3f00000000000000000000000000000000c41d",
    real: Boolean(real),
    candles: candleSets["1h"],
    candleSets,
    injectiveSets,
    backtest: (payload) => demoBacktest(payload.days, now, payload.equity, real ? lastClose : null),
    balance: start + realised,
    available: (start + realised - 20).toFixed(2),
    config: {
      network: "testnet",
      market: { ticker: "BTC/USDC PERP", market_id: "", quote_denom: "" },
      min_deposit_usd: "50",
      max_deposit_usd: "200",
      public_host: "",
      presets: [{ id: "trend", name: "Trend", summary: "", tuning: TUNING }],
      plan: { decision_interval_s: CHECK_EVERY / 1000, risk_per_trade: "0.01", daily_loss: "0.06" },
      agent_available: true,
    },
    checked: { grantee: "", marketId: "", ttlSeconds: 2_592_000, grants: [] },
    agent: {
      status: "active",
      halted_by_operator: false,
      preset: "trend",
      tuning: structuredClone(TUNING.defaults),
      custom: false,
      settings: settingsLine(TUNING, TUNING.defaults),
      next_run_ms: now - CHECKED_AGO + CHECK_EVERY,
      now_ms: now,
      last_checked_ms: decisions[0].created_ms,
      explorer_tx: "",
      position: {
        side: openSide,
        quantity: quantity.toFixed(4),
        entry_price: entry,
        unrealized_pnl_usd: unrealized,
        stop_price: stop,
        take_profit_price: take,
        loss_if_stopped_usd: String(RISK_USD),
        stop_tx_hash: null,
        opened_ms: at(open.ago),
        unrealized_r: unrealized / RISK_USD,
      },
      position_unavailable: false,
      daily_loss: { used_usd: "0.00", limit_usd: "12.00" },
      performance: {
        active: true,
        since_ms: points[0][0],
        until_ms: null,
        start_equity: String(start),
        equity: equity.toFixed(2),
        net_usd: (equity - start).toFixed(2),
        transfers_usd: "0",
        transfers: [],
        trades: trades.length,
        history_too_short: false,
        points,
        hold_usd: ((start * lastClose) / candles[candles.length - 170][4] - start).toFixed(2),
      },
      decisions,
      trades,
      stats: { trades: trades.length, wins, losses: trades.length - wins, win_rate: wins / trades.length, avg_r: null, best_r: null, worst_r: null, avg_hold_ms: null, max_drawdown_pct: null },
      memory: {
        cases: trades.length,
        lessons: exampleLessons(trades),
        playbook,
      },
      market: {
        ...MARKET_THEN,
        bias,
        themes: ["etf_flows", "macro_rates"],
        summary: "Fund inflows held up while traders wait for the next rate decision.",
        headlines: [
          { title: "Example: spot funds extend their run of weekly inflows", link: "", source: "Example", published_ms: now - 42 * 60_000 },
          { title: "Example: traders trim leverage ahead of the rate decision", link: "", source: "Example", published_ms: now - 2.4 * HOUR },
          { title: "Example: options desks price a quieter week", link: "", source: "Example", published_ms: now - 5 * HOUR },
        ],
      },
      telegram: { available: false, linked: false, display: null },
    },
  };
}

// A made-up backtest for the example account, in the shape the server answers with. Nothing is
// replayed: the numbers follow a fixed seed so the same period always shows the same example.
export function demoBacktest(days, now, equity = "200.00", near = null) {
  const next = random(7000 + days);
  const scale = near ? near / 72_500 : 1; // around the real price when the example has one
  const end = now - (now % HOUR);
  const from = end - days * 24 * HOUR;
  const count = Math.max(3, Math.round(days * 0.9));
  let value = Number(equity);
  const curve = [[from, value.toFixed(2)]];
  const trades = [];
  const reasons = { take_profit: 0, stop: 0, exit_rule: 0, end: 0 };
  let level = (71_500 + next() * 2_000) * scale;
  for (let index = 0; index < count; index += 1) {
    const opened = from + Math.floor(((index + next() * 0.6) / count) * (end - from - 6 * HOUR));
    const closed = opened + Math.round((2 + next() * 14) * HOUR);
    const roll = next();
    const reason = roll < 0.32 ? "take_profit" : roll < 0.82 ? "stop" : "exit_rule";
    const r = reason === "take_profit" ? 1.8 + next() * 0.8 : reason === "stop" ? -1 : -0.5 + next() * 0.8;
    const risk = value * 0.01; // the example's own risk per trade
    const pnl = r * risk;
    const side = next() < 0.6 ? "long" : "short";
    const move = r * 0.006 * level;
    const exit = side === "long" ? level + move : level - move;
    value += pnl;
    reasons[reason] += 1;
    curve.push([Math.min(closed, end), value.toFixed(2)]);
    trades.push({
      side, opened_ms: opened, closed_ms: Math.min(closed, end), entry_price: level.toFixed(2), exit_price: exit.toFixed(2),
      quantity: "0.0010", reason, pnl_usd: pnl.toFixed(4), fees_usd: "0.0700", funding_usd: "-0.0100", r: Math.round(r * 100) / 100,
    });
    level = exit + (next() - 0.5) * 900 * scale;
  }
  curve.push([end, value.toFixed(2)]);
  const net = value - Number(equity);
  const wins = trades.filter((trade) => Number(trade.pnl_usd) > 0).length;
  let peak = Number(equity);
  let worst = 0;
  curve.forEach(([, point]) => {
    peak = Math.max(peak, Number(point));
    worst = Math.max(worst, (peak - Number(point)) / peak);
  });
  const rs = trades.map((trade) => trade.r);
  return {
    ok: true,
    preset: "trend",
    days,
    from_ms: from,
    to_ms: end,
    start_equity: Number(equity).toFixed(2),
    end_equity: value.toFixed(2),
    summary: {
      trades: count, wins, win_rate: Math.round((wins / count) * 1000) / 1000, net_usd: net.toFixed(2),
      net_pct: Math.round((net / Number(equity)) * 10_000) / 100, max_drawdown_pct: Math.round(worst * 10_000) / 100,
      avg_r: Math.round((rs.reduce((a, b) => a + b, 0) / rs.length) * 100) / 100, best_r: Math.max(...rs), worst_r: Math.min(...rs),
      fees_usd: (0.07 * count).toFixed(2), funding_usd: (-0.01 * count).toFixed(2), longest_losing_streak: 3,
      hold_btc_pct: days === 7 ? 3.4 : days === 30 ? -6.1 : 9.8, decisions: days * 96, rules_ready: count * 2, by_reason: reasons,
    },
    blocked: { COOLDOWN: Math.round(count * 0.8) },
    curve,
    trades,
    assumptions: {
      rules_only: true, prices: "a made-up example", exits: "1-minute bars", taker_fee_bps: 5, spread_bps: 8, slippage_bps: 2,
      costs: "assumed", funding: "made up", fomc_calendar: true, event_risk: false,
    },
    as_of_ms: now,
  };
}
