// A backtest played back on the hourly bars it was tested on. Candles appear one by one, each trade
// opens and closes on the chart where it did with its stop and target drawn, the account's value grows
// in a pane under them, and the panel beside the chart keeps the score. Everything comes from one
// answer of /onboard/backtest: nothing is asked of the server while it plays.
import { shape } from "./chart.js";
import { createPriceChart } from "./pricechart.js";
import { frameAt, replayFrames } from "./replay-frames.js";

const HOUR = 3_600_000;
export const SPEEDS = [
  { label: "0.5×", bars: 4 },
  { label: "1×", bars: 8 },
  { label: "4×", bars: 32 },
  { label: "16×", bars: 128 },
];
const DEFAULT_SPEED = 2;
const TAPE_ROWS = 6;
const REASONS = { take_profit: "Take-profit", stop: "Stop-loss", exit_rule: "Exit rule", end: "Still open at the end", period_end: "Period end" };
const MINUS = "−";

function node(tag, className, text) {
  const made = document.createElement(tag);
  if (className) made.className = className;
  if (text !== undefined) made.textContent = text;
  return made;
}

function button(className, label, text) {
  const made = node("button", className, text);
  made.type = "button";
  if (label) made.setAttribute("aria-label", label);
  return made;
}

// No sign on what rounds to zero, and no colour: "0.00", not a green "+0.00".
const signed = (value, digits = 2) => {
  const sign = Math.sign(Math.round(value * 10 ** digits));
  return `${sign < 0 ? MINUS : sign > 0 ? "+" : ""}${Math.abs(value).toFixed(digits)}`;
};
const quote = (value) => value.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const clock = (ms) => new Date(ms).toLocaleString("en-GB", { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
const cents = (value) => Math.sign(Math.round(value * 100));
const tone = (value) => (cents(value) > 0 ? "gain" : cents(value) < 0 ? "loss" : "");

function held(ms) {
  const hours = Math.round(Math.max(0, ms) / HOUR);
  if (hours < 1) return "under 1h";
  return hours < 48 ? `${hours}h` : `${Math.round(hours / 24)} days`;
}

// The card beside a move on the replay's chart. `trade.closed` is unset while it is still open.
function resultRow(trade, done) {
  if (!done) return ["Result", "Still open"];
  if (trade.pnl === null) return ["Result", "Unavailable"];
  return ["Result", `${signed(trade.pnl)} USDC`, tone(trade.pnl)];
}

function entryTip(trade, done) {
  const rows = [["Price", quote(trade.entry)]];
  if (trade.stop !== null) rows.push(["Stop-loss", quote(trade.stop)]);
  if (trade.take !== null) rows.push(["Take-profit", quote(trade.take)]);
  rows.push(resultRow(trade, done));
  return { title: `Opened ${trade.side === "short" ? "short" : "long"}`, when: clock(trade.opened), rows };
}

function exitTip(trade) {
  return {
    title: REASONS[trade.reason] || "Closed",
    when: clock(trade.closed),
    rows: [resultRow(trade, true), ["Price", `${quote(trade.entry)} → ${quote(trade.exit)}`], ["Held", held(trade.closed - trade.opened)]],
  };
}

/** Plays `result` in `root`. Returns `{ destroy }`; the caller drops it when another result shows. */
export function createReplay(root, result, { autoplay = true } = {}) {
  const frames = replayFrames(result);
  if (!frames) return null;
  const { rows, period, start, trades, equity, startEquity } = frames;
  const last = rows.length - 1;
  const label = period === HOUR ? "1H" : "4H";
  let cursor = start;
  let playing = false;
  let speed = DEFAULT_SPEED;
  let frame = 0;
  let clockMs = 0;
  let carry = 0;
  let drawnSignature = "";
  let drawnCursor = -1;
  let selected = null;
  let tapeKeys = "";

  // ---- The layout: the controls, the chart beside the score, and the timeline under both.
  const section = node("section", "replay");
  section.setAttribute("aria-label", "Backtest replay");
  section.tabIndex = -1;

  const bar = node("div", "replay-bar");
  const play = button("replay-play", "Play");
  const back = button("replay-step replay-back", "Back one bar");
  const forward = button("replay-step replay-forward", "Forward one bar");
  const nextTrade = button("replay-next", null, "Next trade");
  const restart = button("replay-restart", "Start again");
  const speeds = node("div", "segmented replay-speed");
  speeds.setAttribute("role", "group");
  speeds.setAttribute("aria-label", "Replay speed");
  const speedButtons = SPEEDS.map((choice, index) => {
    const made = button("", `${choice.label} speed`, choice.label);
    made.addEventListener("click", () => {
      speed = index;
      paintSpeed();
    });
    return made;
  });
  speeds.append(...speedButtons);
  const when = node("p", "replay-clock");
  const end = button("replay-step replay-end", "Show the end");
  const transport = node("div", "replay-transport");
  transport.append(restart, back, play, forward, end);
  bar.append(transport, when, nextTrade, speeds);

  const stage = node("div", "replay-stage");
  const holder = node("div", "replay-chart price-chart");
  holder.setAttribute("role", "img");
  const side = node("aside", "replay-side");
  stage.append(holder, side);

  // The score.
  const value = node("p", "replay-value");
  const change = node("p", "replay-change");
  const score = node("dl", "replay-score");
  const cell = (name) => {
    const box = node("div");
    const dd = node("dd");
    box.append(node("dt", "", name), dd);
    score.append(box);
    return dd;
  };
  const closedCell = cell("Trades");
  const winCell = cell("Win rate");
  const worstCell = cell("Worst drop");
  const position = node("div", "replay-position");
  const event = node("p", "replay-event");
  event.setAttribute("aria-live", "polite");
  const tapeTitle = node("h4", "replay-tape-title", "Closed trades");
  const tape = node("ol", "replay-tape");
  side.append(node("p", "replay-label", "Account value"), value, change, score, position, event, tapeTitle, tape);

  // The timeline: the period, a band per trade coloured by how it ended, and the played part.
  const timeline = node("div", "replay-timeline");
  const track = shape("svg", { class: "replay-track", viewBox: "0 0 1000 24", preserveAspectRatio: "none", "aria-hidden": "true" });
  const played = shape("rect", { class: "replay-played", x: 0, y: 10, height: 4, width: 0, rx: 2 });
  track.append(shape("rect", { class: "replay-rail", x: 0, y: 10, width: 1000, height: 4, rx: 2 }), played);
  const span = Math.max(1, last - start);
  const at = (ms) => {
    const index = rows.findIndex((row) => row[0] + period > ms);
    return (((index < 0 ? last : index) - start) / span) * 1000;
  };
  const bands = trades.map((trade) => {
    const from = Math.max(0, at(trade.opened));
    const to = Math.min(1000, at(trade.closed ?? frames.to));
    const kind = trade.pnl === null || cents(trade.pnl) === 0 ? "" : cents(trade.pnl) > 0 ? " is-win" : " is-loss";
    const rect = shape("rect", { class: "replay-trade", x: from.toFixed(1), y: 7, width: Math.max(2, to - from).toFixed(1), height: 10, rx: 2 });
    track.append(rect);
    return { rect, key: trade.key, kind };
  });
  const scrub = node("input", "replay-scrub");
  scrub.type = "range";
  scrub.min = String(start);
  scrub.max = String(last);
  scrub.step = "1";
  scrub.setAttribute("aria-label", "Replay position");
  const ends = node("p", "replay-ends");
  ends.append(node("span", "", clock(rows[start][0])), node("span", "", clock(rows[last][0] + period)));
  timeline.append(track, scrub, ends);

  stage.insertBefore(timeline, side);
  section.append(bar, stage);
  root.replaceChildren(section);

  const withVolume = rows.some((row) => row[5] > 0);
  const chart = createPriceChart(holder, { onSelect: (key) => select(key), indicators: withVolume ? ["ema", "volume"] : ["ema"], equity: true });

  // ---- Drawing one moment.
  function modelAt(index, state) {
    const marks = [];
    const trips = [];
    const done = new Set(state.closed.map((trade) => trade.key));
    state.opened.forEach((trade) => {
      marks.push({ key: `${trade.key}-in`, kind: trade.side === "short" ? "short" : "long", ms: trade.opened, price: trade.entry, label: `Opened ${trade.side} at ${clock(trade.opened)}`, tip: entryTip(trade, done.has(trade.key)) });
    });
    state.closed.forEach((trade) => {
      if (trade.exit === null) return;
      const win = trade.pnl === null || cents(trade.pnl) === 0 ? null : cents(trade.pnl) > 0;
      marks.push({ key: `${trade.key}-out`, kind: win === null ? "exit" : win ? "win" : "loss", ms: trade.closed, price: trade.exit, label: `${REASONS[trade.reason] || "Closed"} at ${clock(trade.closed)}`, tip: exitTip(trade) });
      trips.push({ entry: { ms: trade.opened, price: trade.entry }, exit: { ms: trade.closed, price: trade.exit }, win });
    });
    const open = state.open;
    return {
      candles: rows.slice(0, index + 1),
      periodMs: period,
      label,
      key: `replay:${result.from_ms}:${period}`,
      trades: trips,
      marks,
      checks: [],
      position: open ? { entry: open.entry, stop: open.stop, take: open.take, openedMs: open.opened } : null,
      last: rows[index][4],
      selected,
      equity: equity.slice(0, index + 1),
      equityBase: startEquity,
    };
  }

  function draw() {
    const state = frameAt(frames, cursor);
    const signature = `${state.opened.length}:${state.closed.length}:${selected}`;
    const model = modelAt(cursor, state);
    const forwardOnly = cursor > drawnCursor && drawnCursor >= 0 && signature === drawnSignature;
    if (!(forwardOnly && chart.update({ candles: model.candles, last: model.last, equity: model.equity }))) {
      const jumped = drawnCursor < 0 || cursor < drawnCursor || cursor - drawnCursor > 64;
      chart.setModel(model);
      if (jumped && drawnCursor >= 0) chart.latest(); // keep the moment being played at the right edge
    }
    drawnSignature = signature;
    drawnCursor = cursor;
    paintScore(state);
  }

  function paintScore(state) {
    const now = state.equity;
    const net = now - startEquity;
    value.textContent = `${now.toFixed(2)} USDC`;
    change.textContent = `${signed(net)} USDC (${signed((net / startEquity) * 100, 1)}%)`;
    change.className = `replay-change ${tone(net)}`;
    const wins = state.closed.filter((trade) => trade.pnl !== null && cents(trade.pnl) > 0).length;
    closedCell.textContent = String(state.closed.length);
    winCell.textContent = state.closed.length ? `${Math.round((wins / state.closed.length) * 100)}%` : "None yet";
    worstCell.textContent = `${(state.worst * 100).toFixed(1)}%`;

    // The open trade, or what the rules are waiting for.
    const open = state.open;
    position.replaceChildren();
    position.classList.toggle("is-open", Boolean(open));
    if (open) {
      const worth = (rows[cursor][4] - open.entry) * open.quantity * (open.side === "short" ? -1 : 1);
      const head = node("p", "replay-position-head");
      const sideName = node("span", "trade-side", open.side === "short" ? "Short" : "Long");
      sideName.dataset.side = open.side;
      head.append(sideName, node("span", `replay-worth ${tone(worth)}`, `${signed(worth)} USDC`));
      const levels = node("dl", "replay-levels");
      [["Entry", open.entry], ["Stop-loss", open.stop], ["Take-profit", open.take]].forEach(([name, level]) => {
        if (level === null) return;
        const box = node("div");
        box.append(node("dt", "", name), node("dd", "", quote(level)));
        levels.append(box);
      });
      position.append(head, levels);
    } else {
      position.append(node("p", "replay-flat", "No position."));
    }

    const done = new Set(state.closed.map((trade) => trade.key));
    bands.forEach((band) => band.rect.setAttribute("class", `replay-trade${done.has(band.key) ? band.kind : ""}`));

    // The newest closed trades, newest first. A row that has just arrived rises into place.
    const recent = state.closed.slice(-TAPE_ROWS).reverse();
    const keys = recent.map((trade) => trade.key).join(",");
    if (keys !== tapeKeys) {
      const before = new Set(tapeKeys.split(","));
      tape.replaceChildren(...recent.map((trade) => {
        const row = node("li", `replay-trade-row${before.has(trade.key) ? "" : " is-new"}`);
        const sideName = node("span", "trade-side", trade.side === "short" ? "Short" : "Long");
        sideName.dataset.side = trade.side;
        const result = trade.pnl === null ? "Unavailable" : `${signed(trade.pnl)} USDC`;
        const how = REASONS[trade.reason] || trade.reason || "Closed";
        row.append(sideName, node("span", `replay-trade-result ${tone(trade.pnl || 0)}`, result), node("span", "replay-trade-why", how), node("time", "replay-trade-when", clock(trade.closed)));
        return row;
      }));
      tapeKeys = keys;
    }
    tapeTitle.hidden = recent.length === 0;

    // The newest thing that happened by this bar, or, at the last bar, how the period ended.
    const ending = state.closed[state.closed.length - 1] || null;
    const opening = state.opened[state.opened.length - 1] || null;
    if (cursor >= last) {
      event.textContent = `The end of the period: ${signed(state.equity - startEquity)} USDC over ${state.closed.length} closed trades.`;
    } else if (ending && (!opening || ending.closed >= opening.opened)) {
      event.textContent = `${REASONS[ending.reason] || "Closed"}: ${trade(ending)} ${ending.pnl === null ? "" : `${signed(ending.pnl)} USDC.`}`;
    } else if (opening) {
      event.textContent = `Opened ${opening.side} at ${quote(opening.entry)}${opening.stop === null ? "" : `, stop ${quote(opening.stop)}`}${opening.take === null ? "" : `, target ${quote(opening.take)}`}.`;
    } else {
      event.textContent = "";
    }

    when.textContent = clock(rows[cursor][0] + period);
    scrub.value = String(cursor);
    played.setAttribute("width", ((Math.max(0, cursor - start) / span) * 1000).toFixed(1));
    back.disabled = cursor <= start;
    forward.disabled = cursor >= last;
    end.disabled = cursor >= last;
    holder.setAttribute("aria-label", `Replay at ${clock(rows[cursor][0] + period)}: ${state.closed.length} trades closed, the account at ${now.toFixed(2)} USDC.`);
  }

  function trade(item) {
    return `${item.side === "short" ? "short" : "long"} from ${quote(item.entry)} to ${item.exit === null ? "?" : quote(item.exit)},`;
  }

  // ---- Playing.
  function paintPlay() {
    play.classList.toggle("is-playing", playing);
    play.setAttribute("aria-label", playing ? "Pause" : cursor >= last ? "Play again" : "Play");
    section.classList.toggle("is-playing", playing);
  }

  function paintSpeed() {
    speedButtons.forEach((made, index) => made.setAttribute("aria-pressed", String(index === speed)));
  }

  function tick(time) {
    frame = 0;
    if (!playing) return;
    // Hidden (another page, another tab): it waits where it is.
    if (!section.isConnected || section.offsetParent === null || document.visibilityState !== "visible") {
      pause();
      return;
    }
    const elapsed = clockMs ? Math.min(250, time - clockMs) : 0;
    clockMs = time;
    carry += (elapsed / 1000) * SPEEDS[speed].bars;
    const steps = Math.floor(carry);
    if (steps > 0) {
      carry -= steps;
      cursor = Math.min(last, cursor + steps);
      draw();
    }
    if (cursor >= last) {
      pause();
      return;
    }
    frame = requestAnimationFrame(tick);
  }

  function begin() {
    if (cursor >= last) {
      cursor = start;
      tapeKeys = "";
      draw();
    }
    playing = true;
    clockMs = 0;
    carry = 0;
    paintPlay();
    if (!frame) frame = requestAnimationFrame(tick);
  }

  function pause() {
    playing = false;
    if (frame) cancelAnimationFrame(frame);
    frame = 0;
    paintPlay();
  }

  function seek(index) {
    cursor = Math.max(start, Math.min(last, index));
    draw();
    paintPlay();
  }

  function select(key) {
    selected = key;
    chart.select(key);
  }

  play.addEventListener("click", () => (playing ? pause() : begin()));
  back.addEventListener("click", () => {
    pause();
    seek(cursor - 1);
  });
  forward.addEventListener("click", () => {
    pause();
    seek(cursor + 1);
  });
  restart.addEventListener("click", () => {
    pause();
    tapeKeys = "";
    seek(start);
  });
  end.addEventListener("click", () => {
    pause();
    seek(last);
  });
  // The bar where the next trade opens, played up to it.
  nextTrade.addEventListener("click", () => {
    pause();
    const close = rows[cursor][0] + period;
    const upcoming = trades.find((item) => item.opened >= close);
    if (!upcoming) {
      seek(last);
      return;
    }
    const index = rows.findIndex((row) => row[0] + period > upcoming.opened);
    seek(index < 0 ? last : index);
  });
  scrub.addEventListener("input", () => {
    pause();
    seek(Number(scrub.value));
  });
  // Space plays and pauses, the arrows step a bar, while the replay itself has the focus.
  section.addEventListener("keydown", (press) => {
    if (press.target !== section) return;
    if (press.key === " ") {
      press.preventDefault();
      if (playing) pause();
      else begin();
    } else if (press.key === "ArrowLeft" || press.key === "ArrowRight") {
      press.preventDefault();
      pause();
      seek(cursor + (press.key === "ArrowRight" ? 1 : -1));
    }
  });

  paintSpeed();
  draw();
  paintPlay();
  // A visitor who asked for less motion sees the end; everyone else watches it play.
  const calm = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  if (calm || !autoplay) seek(calm ? last : start);
  else begin();

  return {
    destroy() {
      pause();
      chart.destroy();
      section.remove();
    },
    // For the browser tests: where the replay stands.
    state() {
      const now = frameAt(frames, cursor);
      return { cursor, start, last, playing, period, closed: now.closed.length, open: Boolean(now.open), equity: now.equity };
    },
    pause,
    seek,
  };
}
