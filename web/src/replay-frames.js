// The frames of a backtest replay, worked out from one /onboard/backtest answer. No page here, so
// the maths is tested on its own.
import { aggregate } from "./chart.js";

const HOUR = 3_600_000;
const DAY = 24 * HOUR;
const LONG_PERIOD_DAYS = 45; // past this the replay draws 4-hour bars, so it stays a watchable length

/**
 * The replay's frames, worked out once from a backtest answer: the bars (4-hour past 45 days), where
 * the tested period starts among them, the trades, and the account's value at each bar's close: what
 * the closed trades left plus what the open one is worth at that close.
 */
export function replayFrames(result) {
  const hourly = (result.bars || []).map((row) => row.map(Number)).filter((row) => (row.length === 5 || row.length === 6) && row.every(Number.isFinite));
  if (hourly.length < 2) return null;
  const days = (result.to_ms - result.from_ms) / DAY;
  const period = days > LONG_PERIOD_DAYS ? 4 * HOUR : HOUR;
  const rows = period === HOUR ? hourly : aggregate(hourly, period);
  const start = Math.max(0, rows.findIndex((row) => row[0] + period > result.from_ms));
  const trades = (result.trades || [])
    .map((trade, index) => ({
      key: `bt-${index}`,
      side: trade.side,
      opened: trade.opened_ms,
      closed: trade.closed_ms ?? null,
      entry: Number(trade.entry_price),
      exit: trade.exit_price === null || trade.exit_price === undefined ? null : Number(trade.exit_price),
      stop: trade.stop_price === null || trade.stop_price === undefined ? null : Number(trade.stop_price),
      take: trade.take_price === null || trade.take_price === undefined ? null : Number(trade.take_price),
      quantity: Number(trade.quantity),
      pnl: trade.pnl_usd === null || trade.pnl_usd === undefined ? null : Number(trade.pnl_usd),
      r: trade.r ?? null,
      reason: trade.reason,
    }))
    .sort((a, b) => a.opened - b.opened);
  const startEquity = Number(result.start_equity);
  const curve = (result.curve || []).map(([ms, value]) => [ms, Number(value)]).sort((a, b) => a[0] - b[0]);
  const equity = new Array(rows.length).fill(null);
  let point = 0;
  let realized = curve.length ? curve[0][1] : startEquity;
  for (let index = start; index < rows.length; index += 1) {
    const close = rows[index][0] + period;
    while (point < curve.length && curve[point][0] <= close) {
      realized = curve[point][1];
      point += 1;
    }
    const open = trades.find((trade) => trade.opened < close && (trade.closed === null || trade.closed >= close));
    const worth = open ? (rows[index][4] - open.entry) * open.quantity * (open.side === "short" ? -1 : 1) : 0;
    equity[index] = Math.round((realized + worth) * 100) / 100;
  }
  return { rows, period, start, trades, equity, startEquity, from: result.from_ms, to: result.to_ms };
}

/** What has happened by the close of bar `index`: the trades opened and closed, the one still open. */
export function frameAt(frames, index) {
  const close = frames.rows[index][0] + frames.period;
  const opened = frames.trades.filter((trade) => trade.opened < close);
  const closed = opened.filter((trade) => trade.closed !== null && trade.closed < close);
  const open = opened.find((trade) => trade.closed === null || trade.closed >= close) || null;
  let peak = frames.startEquity;
  let worst = 0;
  // Measured on the value the line draws, the open trade included, so the number and the line agree.
  // (The backtest's own summary measures closed trades only, and says so.)
  for (let at = frames.start; at <= index; at += 1) {
    const value = frames.equity[at];
    if (value === null) continue;
    peak = Math.max(peak, value);
    worst = Math.max(worst, peak > 0 ? (peak - value) / peak : 0);
  }
  return { close, opened, closed, open, worst, equity: frames.equity[index] ?? frames.startEquity };
}
