// The lab page's arithmetic, apart from the DOM so it can be tested. Nothing here recomputes a
// replay: it reads what the lab worker saved (trades, decisions, curves, study results) and works
// out what the screen shows at the replay clock.

export const MIN = 60_000;
export const MIN15 = 15 * MIN;
export const HOUR = 60 * MIN;
export const DAY = 24 * HOUR;
export const CHUNK = 7 * DAY; // the replay reads bars and decisions a week at a time
export const MINUS = "−";

// ---------------------------------------------------------------------- numbers and times
const pad = (n) => String(n).padStart(2, "0");

export function utcDay(ms) {
  const d = new Date(ms);
  return `${d.getUTCFullYear()}-${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())}`;
}

export function utcMinute(ms) {
  const d = new Date(ms);
  return `${utcDay(ms)} ${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}`;
}

export function utcShort(ms) {
  const d = new Date(ms);
  return `${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())} ${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}`;
}

export function fixed(value, places = 2) {
  const number = Number(value);
  if (!Number.isFinite(number)) return "–";
  const text = Math.abs(number).toLocaleString("en-US", { minimumFractionDigits: places, maximumFractionDigits: places });
  return number < 0 && Number(text.replace(/,/g, "")) !== 0 ? `${MINUS}${text}` : text;
}

export function signed(value, places = 2) {
  const number = Number(value);
  if (!Number.isFinite(number)) return "–";
  const text = fixed(number, places);
  return number > 0 && Number(text.replace(/,/g, "")) !== 0 ? `+${text}` : text;
}

// Enough decimals for the price's size: Bitcoin to a tenth, a coin under a dollar to six places.
export function price(value) {
  const number = Number(value);
  if (!Number.isFinite(number)) return "–";
  const size = Math.abs(number);
  const places = size >= 1000 ? 1 : size >= 10 ? 2 : size >= 1 ? 4 : 6;
  return number.toLocaleString("en-US", { maximumFractionDigits: places });
}

export function share(value) {
  return value == null || !Number.isFinite(Number(value)) ? "–" : `${Math.round(Number(value) * 100)}%`;
}

export function tone(value) {
  const number = Number(value);
  return !Number.isFinite(number) || number === 0 ? "" : number > 0 ? "gain" : "loss";
}

export function held(ms) {
  const minutes = Math.round(ms / MIN);
  if (minutes < 60) return `${minutes}m`;
  if (minutes < 1440) return `${Math.floor(minutes / 60)}h ${minutes % 60}m`;
  return `${Math.floor(minutes / 1440)}d ${Math.floor((minutes % 1440) / 60)}h`;
}

export function duration(seconds) {
  const s = Math.max(1, Math.round(seconds));
  if (s < 60) return `${s} s`;
  const m = Math.round(s / 60);
  if (m < 60) return `${m} min`;
  return `${Math.floor(m / 60)} h ${m % 60} min`;
}

export function periodText(startMs, endMs) {
  const days = Math.round((endMs - startMs) / DAY);
  const length = days >= 365 * 1.5 ? `${(days / 365.25).toFixed(1)} years` : `${days} days`;
  return `${utcDay(startMs)} to ${utcDay(endMs)} (${length})`;
}

export function presetName(id) {
  return id ? id[0].toUpperCase() + id.slice(1) : "";
}

const COINS = { BTC: "Bitcoin", ETH: "Ether" };

export function coinName(symbol) {
  return COINS[symbol || "BTC"] || symbol;
}

// A research rule in words, e.g. "the 20-day breakout, out under 10 days, long only, stop 3×".
export function ruleText(rule) {
  if (!rule) return "";
  return `the ${rule.entry_days}-day breakout, out under ${rule.exit_days} days, ${valueText("direction", rule.direction)}, stop ${Number(rule.stop_atr)}×`;
}

// What a study or run tests, short: "Trend", "20-day breakout", "Trend, Ether".
export function subjectName(preset, rule, symbol) {
  const what = rule ? `${rule.entry_days}-day breakout` : presetName(preset);
  return symbol && symbol !== "BTC" ? `${what}, ${coinName(symbol)}` : what;
}

// What a study is, in one sentence.
export function studySentence(kindName, spec) {
  const size = `${fixed(spec.equity)} USDC`;
  const restart = spec.restart ? `starting again from ${size} every ${spec.restart}` : `starting from ${size} with no restart`;
  const trail = spec.trail_r ? `, a stop that trails at ${spec.trail_r}× its first distance` : "";
  const what = spec.rule ? `${ruleText(spec.rule)} (a research rule: live does not trade it)` : presetName(spec.preset);
  const costs = spec.symbol && spec.symbol !== "BTC" && spec.costs === "measured" ? "assumed costs (only Bitcoin's book is recorded)" : `${spec.costs} costs`;
  const funding = spec.funding === "injective" ? ", paying Injective's hourly funding" : "";
  return `${kindName} of ${what} on ${coinName(spec.symbol)} from ${periodText(spec.start_ms, spec.end_ms)}, ${restart}${trail}, with ${spec.market} fees and ${costs}${funding}.`;
}

// A run's label in words: grid points are labelled with their settings as JSON.
export function runLabel(label) {
  try {
    const parsed = JSON.parse(label);
    if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) return paramsText(parsed);
  } catch {
    // Not JSON: already words.
  }
  return label;
}

// What the checks will not be able to judge on this period.
export function periodWarnings(kind, startMs, endMs, restart, trainMonths) {
  if (kind === "replay") return [];
  const months = (endMs - startMs) / (30.44 * DAY);
  // With no restart the months are the trades that closed in each: the same checks read them.
  const out = [];
  if (months <= trainMonths + 1) out.push(`Fewer months than the ${trainMonths} to choose on plus some to test: the out-of-sample check is not judged.`);
  if (kind === "robustness" && months < 12) out.push("Under 12 months: the too-many-tries check is not judged.");
  return out;
}

export function intervalText(seconds) {
  const s = Number(seconds);
  if (s % 3600 === 0) return s === 3600 ? "every hour" : `every ${s / 3600} hours`;
  return `every ${s / 60} minutes`;
}

// ---------------------------------------------------------------------- settings in words
const SETTING_NAMES = {
  direction: "Direction",
  stop_atr: "Stop distance",
  take_profit_atr: "Take-profit",
  extend_target: "Extended target",
  interval_s: "Decision interval",
  "checks.higher_timeframe.on": "4-hour trend must agree",
  "checks.fomc.on": "Stay out near a Fed decision",
  "checks.fomc.hours": "Hours kept clear of a Fed decision",
  "checks.funding.on": "Funding must not be crowded",
  "checks.funding.bps": "Crowded funding above (bps)",
  "checks.stretched.multiple": "Move needed (× hourly range)",
  "checks.volatility.above": "Volatility ratio above",
  "risk.per_trade": "Risk per trade",
  "risk.leverage": "Leverage cap",
  "risk.daily_loss": "Daily loss limit",
  "rule.entry_days": "Breakout over (days)",
  "rule.exit_days": "Out under (days)",
  "rule.direction": "Direction",
  "rule.stop_atr": "Stop distance",
};

export function settingName(key) {
  return SETTING_NAMES[key] || key;
}

const SHORT_NAMES = { stop_atr: "stop", take_profit_atr: "take-profit", interval_s: "every", direction: "direction", extend_target: "extended target" };

export function shortName(key) {
  return SHORT_NAMES[key] || settingName(key).toLowerCase();
}

export function valueText(key, value) {
  if (value === true) return "on";
  if (value === false) return "off";
  if (key === "rule.entry_days" || key === "rule.exit_days") return `${Number(value)} days`;
  if (key === "rule.stop_atr") return `${Number(value)}×`;
  if (key === "rule.direction") return valueText("direction", value);
  if (key === "direction") return { both: "long and short", long: "long only", short: "short only" }[value] || String(value);
  if (key === "stop_atr" || key === "take_profit_atr") return `${Number(value)}×`;
  if (key === "interval_s") {
    const s = Number(value);
    return s % 3600 === 0 ? `${s / 3600} h` : `${s / 60} min`;
  }
  if (key === "risk.per_trade" || key === "risk.daily_loss") return `${+(Number(value) * 100).toFixed(2)}%`;
  if (key === "risk.leverage") return `${Number(value)}×`;
  return String(value);
}

export function getPath(object, key) {
  return key.split(".").reduce((node, part) => (node == null ? undefined : node[part]), object);
}

// A grid setting's value in a spec: `rule.` settings are the rule's, the rest the tuning's.
export function specValue(spec, key) {
  return key.startsWith("rule.") ? (spec.rule ? spec.rule[key.slice(5)] : undefined) : getPath(spec.tuning, key);
}

// A spec at a grid point: the tuning and the rule with the point's settings in them.
export function atPoint(spec, params) {
  const tuning = JSON.parse(JSON.stringify(spec.tuning));
  const rule = spec.rule ? { ...spec.rule } : null;
  for (const [k, v] of Object.entries(params)) {
    if (k.startsWith("rule.")) {
      if (rule) rule[k.slice(5)] = v;
    } else setPath(tuning, k, v);
  }
  return { tuning, rule };
}

export function setPath(object, key, value) {
  const parts = key.split(".");
  let node = object;
  for (const part of parts.slice(0, -1)) node = node[part];
  node[parts[parts.length - 1]] = value;
}

const same = (a, b) => (typeof a === "number" || typeof b === "number" ? Number(a) === Number(b) : a === b);

// Every setting a grid may vary, from a preset's menus: the menus' lists, and on/off for a check
// that can be turned off.
export function gridChoices(options) {
  const out = [];
  for (const key of ["stop_atr", "take_profit_atr", "interval_s", "direction"]) if (Array.isArray(options[key])) out.push({ key, values: options[key] });
  if (options.extend_target) out.push({ key: "extend_target", values: [true, false] });
  for (const [name, entry] of Object.entries(options.checks || {})) {
    if (entry.toggle) out.push({ key: `checks.${name}.on`, values: [true, false] });
    for (const [param, menu] of Object.entries(entry)) if (param !== "toggle" && Array.isArray(menu)) out.push({ key: `checks.${name}.${param}`, values: menu });
  }
  for (const [param, menu] of Object.entries(options.risk || {})) if (Array.isArray(menu)) out.push({ key: `risk.${param}`, values: menu });
  return out;
}

// The settings a single run is told apart by: where its tuning differs from the base.
export function differences(tuning, base, keys) {
  return keys.filter((key) => !same(getPath(tuning, key), getPath(base, key))).map((key) => `${settingName(key).toLowerCase()} ${valueText(key, getPath(tuning, key))}`);
}

export function paramsText(params) {
  return Object.entries(params)
    .map(([key, value]) => `${settingName(key).toLowerCase()} ${valueText(key, value)}`)
    .join(", ");
}

// ---------------------------------------------------------------------- a study's spec
// The form's state, as the lab API takes it. Only settings with two or more values picked go in the
// grid; one value picked sets it for every run, in the settings under test.
export function buildSpec(form) {
  const spec = { kind: form.kind, preset: form.preset, tuning: form.tuning, market: form.market, costs: form.costs, symbol: form.symbol || "BTC" };
  if (form.funding && form.funding !== "binance") spec.funding = form.funding;
  if (form.rule) spec.rule = form.rule;
  if (form.name) spec.name = form.name;
  if (form.period.kind === "days") spec.days = form.period.days;
  else if (form.period.kind === "ms") {
    spec.start_ms = form.period.start_ms;
    spec.end_ms = form.period.end_ms;
  } else {
    spec.from = form.period.from;
    if (form.period.to) spec.to = form.period.to;
  }
  spec.restart = form.restart || null;
  if (form.kind !== "replay") {
    const grid = {};
    for (const [key, values] of Object.entries(form.grid)) if (values.length >= 2) grid[key] = values;
    spec.grid = grid;
    spec.train_months = form.trainMonths;
  }
  if (form.kind === "robustness") spec.seeds = form.seeds;
  if (form.trail) spec.trail_r = form.trail;
  return spec;
}

export function gridSize(grid) {
  return Object.values(grid).reduce((n, values) => n * (values.length >= 2 ? values.length : 1), 1);
}

// ---------------------------------------------------------------------- a run's trades at the clock
export function prepareTrades(raw) {
  return raw
    .map((t, i) => ({
      ...t,
      i,
      pnl: Number(t.pnl_usd),
      entry: Number(t.entry_price),
      exit: Number(t.exit_price),
      qty: Number(t.quantity),
      fees: Number(t.fees_usd),
      stop: t.stop_price == null ? null : Number(t.stop_price),
      take: t.take_price == null ? null : Number(t.take_price),
    }))
    .sort((a, b) => a.opened_ms - b.opened_ms)
    .map((t, i) => ({ ...t, i }));
}

// The index of the last item whose `key` is at or before `ms`, or -1.
export function lastAtOrBefore(items, ms, key) {
  let lo = 0;
  let hi = items.length - 1;
  let found = -1;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    if (items[mid][key] <= ms) {
      found = mid;
      lo = mid + 1;
    } else hi = mid - 1;
  }
  return found;
}

// What the closed trades add up to at any moment: net, wins and the worst fall from a peak, with
// the open trade marked at a price. One position at a time, as the engine trades.
export class Ledger {
  constructor(trades, startEquity, fromMs) {
    this.start = startEquity;
    this.fromMs = fromMs;
    this.byOpen = trades;
    this.byClose = trades.slice().sort((a, b) => a.closed_ms - b.closed_ms);
    this.net = [];
    this.wins = [];
    this.worst = [];
    this.heldBefore = [];
    let net = 0;
    let wins = 0;
    let peak = startEquity;
    let worst = 0;
    for (const t of this.byClose) {
      net += t.pnl;
      wins += t.pnl > 0 ? 1 : 0;
      peak = Math.max(peak, startEquity + net);
      worst = Math.max(worst, peak - (startEquity + net));
      this.net.push(net);
      this.wins.push(wins);
      this.worst.push(worst);
    }
    let heldSum = 0;
    for (const t of trades) {
      this.heldBefore.push(heldSum);
      heldSum += t.closed_ms - t.opened_ms;
    }
  }

  // The trade open at `ms` (opened at or before it, closed after it), or null.
  openAt(ms) {
    const k = lastAtOrBefore(this.byOpen, ms, "opened_ms");
    const t = k >= 0 ? this.byOpen[k] : null;
    return t && t.closed_ms > ms ? t : null;
  }

  at(ms, markPrice) {
    const k = lastAtOrBefore(this.byClose, ms, "closed_ms");
    const closed = k + 1;
    const net = k >= 0 ? this.net[k] : 0;
    const open = this.openAt(ms);
    let unrealized = 0;
    if (open && Number.isFinite(markPrice)) unrealized = (open.side === "long" ? 1 : -1) * (markPrice - open.entry) * open.qty - open.fees / 2;
    const opened = lastAtOrBefore(this.byOpen, ms, "opened_ms");
    let heldMs = opened >= 0 ? this.heldBefore[opened] : 0;
    if (opened >= 0) heldMs += Math.min(ms, this.byOpen[opened].closed_ms) - this.byOpen[opened].opened_ms;
    const elapsed = Math.max(1, ms - this.fromMs);
    return {
      closed,
      wins: k >= 0 ? this.wins[k] : 0,
      net,
      equity: this.start + net + unrealized,
      unrealized,
      open,
      worst: k >= 0 ? this.worst[k] : 0,
      exposure: Math.min(1, heldMs / elapsed),
      reached: opened + 1,
    };
  }

  // The last few entries and exits at or before `ms`, newest first.
  recent(ms, count = 7) {
    const k = lastAtOrBefore(this.byOpen, ms, "opened_ms");
    const events = [];
    for (let i = k; i >= 0 && events.length < count + 1; i--) {
      const t = this.byOpen[i];
      if (t.closed_ms <= ms) events.push({ t: t.closed_ms, kind: t.pnl >= 0 ? "win" : "loss", trade: t, exit: true });
      events.push({ t: t.opened_ms, kind: "entry", trade: t, exit: false });
    }
    return events.sort((a, b) => b.t - a.t).slice(0, count);
  }
}

// A saved curve ([ms, "equity"] pairs) up to `ms`, and its worst fall from a peak.
export function curveUpTo(curve, ms) {
  const points = [];
  let peak = -Infinity;
  let worst = 0;
  let worstPct = 0;
  for (const [t, value] of curve) {
    if (t > ms) break;
    const v = Number(value);
    points.push([t, v]);
    peak = Math.max(peak, v);
    if (peak - v > worst) {
      worst = peak - v;
      worstPct = peak > 0 ? worst / peak : 0;
    }
  }
  return { points, worst, worstPct };
}

// ---------------------------------------------------------------------- the decision recorder
const CHECK_NAMES = {
  trend: "1-hour trend",
  momentum_1h: "1-hour move agrees",
  momentum_4h: "4-hour move agrees",
  higher_timeframe: "4-hour trend agrees",
  event_risk: "News risk",
  fomc: "Away from a Fed decision",
  funding: "Funding not crowded",
  stretched: "Move stretched far enough",
  volatility: "Volatility high enough",
  direction: "Direction allowed",
};

const REFUSALS = {
  COOLDOWN: "the account was resting after a loss",
  DAILY_LOSS_LIMIT: "the day's loss limit had been reached",
  DRAWDOWN_LIMIT: "the account had hit its drawdown limit and stopped",
  OVER_CAP: "the account was over its size cap",
  TP_TOO_CLOSE: "the take-profit was too close to cover the costs",
  SIZE_TOO_SMALL: "the position would have been under the market's minimum size",
  BALANCE_TOO_LOW: "the balance was too low",
  WINDOW_USED: "an entry had already been made in this 15-minute window",
  BOOK_TOO_THIN: "the book was too thin",
};

export function checkName(id) {
  return CHECK_NAMES[id] || id;
}

export function checkValue(id, value) {
  if (value === null || value === undefined) return id === "event_risk" ? "no past record" : id === "fomc" ? "none in view" : "–";
  if (id === "fomc") return `${value} h away`;
  if (id === "funding") return `${value} bps`;
  return String(value);
}

// One line on what the rules made of this decision, and its tone for the box around it.
export function verdict(decision) {
  const action = decision.action;
  if (action === "entered") return { tone: "go", text: `Entered ${decision.side}: every rule passed and every entry check cleared.` };
  if (action === "exit_rule") return { tone: "hold", text: `Closed the ${decision.position} position: the exit rule fired.` };
  if (action === "held") return { tone: "hold", text: `Holding ${decision.position}: while a position is open, only the exit rule is asked.` };
  if (action && action !== "waited") return { tone: "block", text: `The rules said ${decision.side}, but ${REFUSALS[action] || action.toLowerCase().replace(/_/g, " ")}.` };
  const failed = (decision.checks || []).filter((c) => c[1] === false).map((c) => checkName(c[0]).toLowerCase());
  if (failed.length) return { tone: "", text: `Waiting: ${failed.join(", ")} did not pass.` };
  return { tone: "", text: "Waiting: the rules see no direction yet." };
}

export function marketRows(decision) {
  const f = decision.features || {};
  const pct = (v, p = 2) => (v == null ? "–" : `${signed(v, p)}%`);
  return [
    ["Hourly range (ATR)", f.atr_1h_pct == null ? "–" : `${fixed(f.atr_1h_pct, 2)}%`],
    ["1-hour trend", f.trend || "–"],
    ["Move, 1 hour", pct(f.ret_1h_pct)],
    ["Move, 4 hours", pct(f.ret_4h_pct)],
    ["Move, 24 hours", pct(f.ret_24h_pct)],
    ["Volatility ratio", f.volatility_ratio == null ? "–" : fixed(f.volatility_ratio, 2)],
    ["Round-trip cost", f.round_trip_cost_bps == null ? "–" : `${fixed(f.round_trip_cost_bps, 1)} bps`],
    ["Funding, average", decision.funding_bps == null ? "–" : `${fixed(decision.funding_bps, 2)} bps`],
    ["4-hour trend", decision.frame_4h || "–"],
    ["Next Fed decision", decision.fomc_in_hours == null ? "none in view" : `in ${fixed(decision.fomc_in_hours, 1)} h`],
  ];
}

// ---------------------------------------------------------------------- the sweep
export function chooseAxes(keys) {
  const pick = (preferred, taken) => preferred.find((k) => keys.includes(k) && !taken.includes(k)) || keys.find((k) => !taken.includes(k)) || null;
  const columns = pick(["take_profit_atr"], []);
  const rows = pick(["stop_atr"], [columns]);
  const maps = pick(["interval_s"], [columns, rows]);
  return { columns, rows, maps };
}

// The candidates laid out as maps: one per value of `maps`, rows by `rows`, columns by `columns`,
// every other grid setting held at the value in `fixedValues`.
export function heatMaps(grid, candidates, axes, fixedValues) {
  const values = (key) => (key ? grid[key] : [null]);
  const matches = (c, key, value) => key === null || same(c.params[key], value);
  const held = Object.keys(grid).filter((k) => k !== axes.columns && k !== axes.rows && k !== axes.maps);
  const pool = candidates.filter((c) => held.every((k) => same(c.params[k], fixedValues[k])));
  return values(axes.maps).map((mapValue) => ({
    value: mapValue,
    rows: values(axes.rows).map((rowValue) => ({
      value: rowValue,
      cells: values(axes.columns).map((columnValue) => ({
        value: columnValue,
        candidate: pool.find((c) => matches(c, axes.maps, mapValue) && matches(c, axes.rows, rowValue) && matches(c, axes.columns, columnValue)) || null,
      })),
    })),
  }));
}

// A colour step from -4 to 4 for a result against the largest result on the maps.
export function heatStep(value, scale) {
  if (!Number.isFinite(value) || !scale) return 0;
  const step = Math.ceil((Math.min(1, Math.abs(value) / scale)) * 4);
  return value > 0 ? step : value < 0 ? -step : 0;
}

// The candidates one step away on one setting, as compute.neighbours finds them.
export function neighbours(grid, candidates, params) {
  const out = [];
  for (const [key, values] of Object.entries(grid)) {
    const at = values.findIndex((v) => same(v, params[key]));
    if (at < 0) continue;
    for (const step of [-1, 1]) {
      const near = values[at + step];
      if (near === undefined) continue;
      const wanted = { ...params, [key]: near };
      const found = candidates.find((c) => Object.keys(grid).every((k) => same(c.params[k], wanted[k])));
      if (found) out.push({ key, value: near, candidate: found });
    }
  }
  return out;
}

// A candidate's result over the last `months` of the study (all of them when null), from the matrix.
export function totalOver(matrix, column, months) {
  const rows = months ? matrix.slice(-months) : matrix;
  return rows.reduce((sum, row) => sum + (row[column] || 0), 0);
}

export function isBase(params, base) {
  return Object.keys(params).every((k) => same(params[k], base[k]));
}

// ---------------------------------------------------------------------- the checks
export function gateText(gate, result) {
  const d = gate.detail || {};
  if (gate.state === "na") return d.why ? `Not judged: ${d.why}.` : "Not judged.";
  switch (gate.id) {
    case "out_of_sample":
      return `${d.tested_months} months tested on settings chosen before them: ${signed(d.total)} USDC in all, ${share(d.positive_share)} of months above zero.`;
    case "neighbours":
      return `The settings under test end at ${signed(d.base)} USDC; the ${d.neighbours.length} a step away end between ${signed(Math.min(...d.neighbours))} and ${signed(Math.max(...d.neighbours))}.`;
    case "timing":
      return `${d.runs} runs, decisions 0 to 14 minutes late: middle ${signed(d.median)} USDC, worst ${signed(d.worst)}, best ${signed(d.best)}.`;
    case "costs": {
      const by = d.by_multiple || {};
      return `At the measured costs ${signed(by["1"])} USDC, at 1.5 times ${signed(by["1.5"])}, at twice ${signed(by["2"])}.`;
    }
    case "regimes": {
      const parts = ["up", "sideways", "down"].filter((k) => d.regimes && d.regimes[k]).map((k) => `${k} ${signed(d.regimes[k].pnl_usd)} (${d.regimes[k].trades} trades)`);
      return `By ${coinName(result && result.spec && result.spec.symbol)}'s 30 days before each entry: ${parts.join(", ")}.`;
    }
    case "luck":
      return `${share(d.losing_share)} of ${Number(d.paths || 0).toLocaleString("en-US")} random orders of the same trades end below the start.`;
    case "sample":
      return `${d.trades} trades, ${d.per_year} a year${d.stopped_periods ? `, and ${d.stopped_periods} months stopped by the drawdown limit` : ", and no month stopped by the drawdown limit"}.`;
    case "overfit":
      return `A ${share(d.probability)} chance that the best-looking settings were luck, from ${Number(d.splits || 0).toLocaleString("en-US")} splits of the months.`;
    case "baseline": {
      const hold = d.hold_bitcoin == null ? "" : ` Holding ${coinName(result && result.spec && result.spec.symbol)} the same months: ${signed(d.hold_bitcoin)} (for reference).`;
      return `${signed(d.base)} USDC against ${d.random_runs} random-entry runs: middle ${signed(d.random_median)}, 75th percentile ${signed(d.random_p75)}.${hold}`;
    }
    default:
      return "";
  }
}

export function verdictLine(verdict) {
  if (!verdict) return { robust: false, title: "No verdict", text: "" };
  const judged = verdict.passed + verdict.failed;
  return {
    robust: verdict.robust,
    title: verdict.robust ? "Robust: every check passes" : verdict.failed ? `Not robust: ${verdict.failed} of ${judged} judged checks fail` : "Not robust: some checks could not be judged",
    text: `${verdict.passed} pass, ${verdict.failed} fail, ${verdict.not_judged} not judged.`,
  };
}

// ---------------------------------------------------------------------- two runs side by side
export function tradeDiff(a, b) {
  const byTime = new Map(b.map((t) => [t.opened_ms, t]));
  const onlyA = [];
  const changed = [];
  let shared = 0;
  for (const t of a) {
    const other = byTime.get(t.opened_ms);
    if (!other) {
      onlyA.push(t);
      continue;
    }
    shared++;
    byTime.delete(t.opened_ms);
    if (Math.abs(t.pnl - other.pnl) >= 0.005 || t.reason !== other.reason) changed.push({ a: t, b: other });
  }
  return { shared, onlyA, onlyB: [...byTime.values()].sort((x, y) => x.opened_ms - y.opened_ms), changed };
}

export function chunkRange(index, fromMs, toMs) {
  const start = fromMs + index * CHUNK;
  return [start, Math.min(toMs, start + CHUNK)];
}

export function chunkOf(ms, fromMs) {
  return Math.max(0, Math.floor((ms - fromMs) / CHUNK));
}
