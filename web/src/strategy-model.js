// The working behind the strategy pages and the Apply step, kept apart from the DOM so it is tested
// on its own. A strategy is a preset's rule settings; the limits are always the applier's own.

export const ID_RE = /^[0-9a-f]{16}$/;
const ADDRESS_RE = /^0x[0-9a-f]{40}$/;
const MINUS = "−";

/** The strategy id in a page path, or null: /strategies/<id> and nothing else. */
export function idFromPath(pathname) {
  const match = /^\/strategies\/([^/]+)\/?$/.exec(pathname || "");
  return match && ID_RE.test(match[1]) ? match[1] : null;
}

/** A wallet asked for in the list's query, lowercase, or null when it is not one. */
export function authorFromQuery(search) {
  const value = new URLSearchParams(search || "").get("author");
  const lower = value ? value.toLowerCase() : "";
  return ADDRESS_RE.test(lower) ? lower : null;
}

/** The strategy a page was opened to apply (/?strategy=<id>), or null. */
export function strategyFromQuery(search) {
  const value = new URLSearchParams(search || "").get("strategy");
  return value && ID_RE.test(value) ? value : null;
}

export function shortAddress(address) {
  const text = String(address || "");
  return text.length > 14 ? `${text.slice(0, 6)}…${text.slice(-4)}` : text;
}

/** The settings a wallet signs to run a strategy: its rules exactly, with the wallet's own limits,
 * or the preset's defaults where the wallet has none yet. */
export function withOwnLimits(rules, own, designed) {
  const risk = (own && own.risk) || (designed && designed.risk) || {};
  const out = JSON.parse(JSON.stringify(rules || {}));
  delete out.risk;
  return { ...out, risk: { ...risk } };
}

/** A percent with its sign, no sign on what rounds to zero. */
export function signedPercent(value, digits = 1) {
  const number = Number(value);
  if (!Number.isFinite(number)) return "";
  const sign = Math.sign(Math.round(number * 10 ** digits));
  return `${sign < 0 ? MINUS : sign > 0 ? "+" : ""}${Math.abs(number).toFixed(digits)}%`;
}

export function tone(value) {
  const sign = Math.sign(Math.round(Number(value) * 100));
  return sign > 0 ? "gain" : sign < 0 ? "loss" : "";
}

// Why a publish was refused, in the editor's words.
export const PUBLISH_ERRORS = {
  SAME_AS_PRESET: "These are the preset's own settings. Change at least one rule to make a strategy of your own.",
  BAD_NAME: "Give it a name of 2 to 40 characters, without links or addresses.",
  BAD_DESCRIPTION: "Keep the line under 140 characters, without links or addresses.",
  BAD_TUNING: "These settings are not on the menus.",
  PUBLISH_LIMIT: "You have 3 strategies up, the most a wallet can have. Take one down from its page to put up another.",
  STRATEGIES_FULL: "This server has as many strategies as it holds for now.",
  TAKEN_DOWN: "A strategy with these rules was taken down by the operator.",
  SESSION_REQUIRED: "Your sign-in has ended. Sign in again to publish.",
  RATE_LIMITED: "Too many tries in a minute. Try again shortly.",
  NETWORK: "The server could not be reached.",
};

/** The tree page's shape: one root per preset, each strategy under the one it was made from (or its
 * preset), children oldest first. A node whose parent is not in the list hangs from its preset. */
export function treeOf(nodes, presets) {
  const byId = new Map((nodes || []).map((node) => [node.id, { ...node, kids: [] }]));
  const roots = (presets || []).map((preset) => ({ ...preset, kids: [] }));
  const rootOf = new Map(roots.map((root) => [root.id, root]));
  const ordered = [...byId.values()].sort((a, b) => a.published_ms - b.published_ms || (a.id < b.id ? -1 : 1));
  for (const node of ordered) {
    const parent = node.parent && byId.get(node.parent);
    const home = parent || rootOf.get(node.preset);
    if (home) home.kids.push(node);
  }
  return roots;
}

// Why signing in on a strategy's page did not finish, in the main page's words.
export const SIGN_IN_ERRORS = {
  NO_WALLET: "No wallet found in this browser.",
  NO_ACCOUNT: "The wallet has no account to sign in with.",
  CONNECT_REJECTED: "You closed the connection request. Try again.",
  SIGN_REJECTED: "You rejected the signature. Nothing was sent.",
  REQUEST_PENDING: "Your wallet already has a request open. Finish or close it, then try again.",
  CONFIG_REFUSED: "This server's settings do not match this page. Nothing was signed.",
  IDENTITY_MISMATCH: "The sign-in message named another wallet. Nothing was signed.",
  CHALLENGE_REFUSED: "The sign-in message was not for this site. Nothing was signed.",
  RATE_LIMITED: "Too many tries in a minute. Try again shortly.",
  NETWORK: "The server could not be reached.",
};

// ------------------------------------------------------------------------------- short chips
const DIRECTION_CHIPS = { both: "Both ways", long: "Longs only", short: "Shorts only" };
const pctOfBps = (bps) => `${Number((Number(bps) / 100).toPrecision(2))}%`;
const every = (seconds) => {
  const s = Number(seconds);
  if (s % 3600 === 0) return `${s / 3600}h`;
  return `${Math.round(s / 60)}m`;
};
const span = (from, to, unit = "x") => (from === null || from === undefined || from === "off" ? `${to}${unit}` : `${from}${unit} → ${to}${unit}`);

/** One change as a chip of a few words: "Stop 2x → 1.5x", "Shorts only". From the editor's own values. */
export function chipOf(change) {
  const from = change.from_value;
  const to = change.to_value;
  switch (change.field) {
    case "direction":
      return DIRECTION_CHIPS[to] || change.to;
    case "stop_atr":
      return `Stop ${span(from, to)}`;
    case "take_profit_atr":
      return `Target ${span(from, to)}`;
    case "extend_target":
      return to === "on" ? "Longer target" : "No longer target";
    case "interval_s":
      return `Checks every ${from ? `${every(from)} → ` : ""}${every(to)}`;
    case "checks.fomc":
      return to === "off" ? "No Fed pause" : `Fed pause ${span(from, to, "h")}`;
    case "checks.funding":
      return to === "off" ? "No funding filter" : `Funding filter ${from && from !== "off" ? `${pctOfBps(from)} → ` : ""}${pctOfBps(to)}`;
    case "checks.higher_timeframe":
      return to === "on" ? "4h trend check" : "No 4h trend check";
    case "checks.stretched":
      return `24h move ${span(from, to)}`;
    case "checks.volatility":
      return `Volatility ${span(from, to)}`;
    default:
      return `${change.label}: ${change.to}`;
  }
}

// ------------------------------------------------------------------------------- the result card
/** What the result card says and shows: this strategy, the one it was made from, and holding BTC. */
export function resultView(result) {
  if (!result) return { kind: "none" };
  if (result.error || !result.this || !result.base) return { kind: "error" };
  const mine = Number(result.this.net_pct);
  const theirs = Number(result.base.net_pct);
  const lead = result.window === "since" ? "Since it was published" : "Over the last 30 days";
  let say = `${lead}, its change made about no difference against ${result.base_name}.`;
  if (Number.isFinite(mine) && Number.isFinite(theirs) && Math.abs(mine - theirs) >= 0.05) {
    say = `${lead}, its change did ${mine > theirs ? "better" : "worse"} than ${result.base_name}.`;
  }
  if (!result.this.trades && !result.base.trades) say = `${lead}, neither has traded, so the change has not shown yet.`;
  const hold = result.this.hold_btc_pct;
  return {
    kind: "ready",
    say,
    rows: [
      { key: "this", name: "This one", pct: mine, detail: replayDetail(result.this) },
      { key: "base", name: result.base_name, pct: theirs, path: result.base_path, detail: replayDetail(result.base) },
      { key: "hold", name: "Holding BTC", pct: hold === null || hold === undefined ? null : Number(hold), detail: null },
    ],
  };
}

/** Under a replay's result: how many trades it took and its deepest fall from a high, so a small
 *  difference is not mistaken for a strategy that never traded. */
export function replayDetail(summary) {
  const trades = Number(summary && summary.trades);
  if (!Number.isFinite(trades)) return null;
  if (trades === 0) return "No trades";
  const drop = Number(summary.max_drawdown_pct);
  const fell = Number.isFinite(drop) && drop > 0 ? `, fell at most ${Math.abs(drop).toFixed(1)}%` : "";
  return `${trades} ${trades === 1 ? "trade" : "trades"}${fell}`;
}

/** The line under the result card: which prices were replayed, and why when it is not since publishing. */
export function resultWhen(result, day) {
  const stretch = `${day(result.from_ms)} to ${day(result.to_ms)}`;
  let when;
  if (result.window === "since") when = `${result.capped ? "Its last 90 days" : "Since it was published"}, ${stretch}`;
  else if (result.recent_because === "quiet") when = `Neither has traded since it was published on ${day(result.since_from_ms)}, so the last 30 days: ${stretch}`;
  else when = `It was published less than an hour ago, so the last 30 days: ${stretch}`;
  return `${when}. Rules replayed on the same prices from 100 USDC each. Not real trades.`;
}

/** The three lines as SVG points on one scale: time across, value up, a little room at the edges. */
export function resultLines(lines, width = 600, height = 120) {
  const all = ["this", "base", "hold"].flatMap((key) => (lines && lines[key]) || []);
  if (all.length < 2) return { this: "", base: "", hold: "" };
  const times = all.map(([at]) => at);
  const values = all.map(([, value]) => value);
  const t0 = Math.min(...times);
  const t1 = Math.max(...times);
  const low = Math.min(...values);
  const high = Math.max(...values);
  const spanT = t1 - t0 || 1;
  const spanV = high - low || 1;
  const pad = 6;
  const points = (rows) => (rows || []).map(([at, value]) => `${(((at - t0) / spanT) * width).toFixed(1)},${(pad + (1 - (value - low) / spanV) * (height - 2 * pad)).toFixed(1)}`).join(" ");
  return { this: points(lines.this), base: points(lines.base), hold: points(lines.hold) };
}
