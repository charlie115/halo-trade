// The replay: one saved run played back decision by decision. The price chart, the whole-period
// strip and the equity curve all follow one clock; the recorder shows what the rules saw at it.
// Bars and decisions come a week at a time; the run's trades and curve come once.

import { lab, errorText } from "./api.js";
import { alpha, colours, fit, MONO } from "./canvas.js";
import { clear, h, pill } from "./dom.js";
import * as m from "./model.js";

const SPEEDS = [
  [30 * m.MIN, "30 minutes a second"],
  [2 * m.HOUR, "2 hours a second"],
  [8 * m.HOUR, "8 hours a second"],
  [m.DAY, "1 day a second"],
  [7 * m.DAY, "1 week a second"],
];
const TICK_MS = 125;
const LOOKBACK = 2 * m.DAY; // the price chart's width at most: 192 bars of 15 minutes
const TABLE_ROWS = 20;
const REASONS = { take_profit: "Take-profit", stop: "Stop", exit_rule: "Exit rule", end: "End of test", period_end: "Month end" };

export function mountReplay(root, run) {
  const replay = new Replay(root, run);
  replay.start();
  return () => replay.destroy();
}

class Replay {
  constructor(root, run) {
    this.root = root;
    this.run = run;
    this.interval = Math.max(m.MIN15, Number(run.tuning.interval_s || 900) * 1000);
    this.first = run.from_ms + Number((run.options && run.options.offset_minutes) || 0) * m.MIN;
    this.slots = Math.max(1, Math.ceil((run.to_ms - this.first) / this.interval));
    this.k = 0;
    this.playing = false;
    this.acc = 0;
    this.timer = null;
    this.chunks = new Map();
    this.trades = [];
    this.ledger = new m.Ledger([], Number(run.equity || 100), run.from_ms);
    this.days = [];
    this.fomc = [];
    this.logged = run.first_decision_ms != null;
    this.tableKey = "";
    this.tableShift = 0;
    this.onResize = () => this.render();
    this.onKey = (event) => this.key(event);
  }

  clock() {
    return Math.min(this.run.to_ms, this.first + this.k * this.interval);
  }

  // ------------------------------------------------------------------ the page
  build() {
    const k = (id, label, cls) => h("div", { class: `lab-kpi ${cls || ""}`.trim() }, h("span", { text: label }), h("strong", { id, text: "–" }));
    this.speed = h("select", { "aria-label": "Replay speed" }, SPEEDS.map(([ms, label]) => h("option", { value: ms, text: label })));
    this.speed.value = String(this.run.to_ms - this.run.from_ms > 120 * m.DAY ? m.DAY : 2 * m.HOUR);
    this.scrub = h("input", { type: "range", min: 0, max: this.slots - 1, value: 0, "aria-label": "Replay position" });
    this.playButton = h("button", { class: "primary lab-play", type: "button", text: "Play" });
    this.symbol = this.run.symbol || "BTC";
    this.price = h("canvas", { class: "lab-price", "aria-label": `${m.coinName(this.symbol)} price around the replay clock, with entries, exits, stops and take-profits` });
    this.overview = h("canvas", { class: "lab-overview", "aria-label": "The whole period: select to move the clock there" });
    this.equity = h("canvas", { class: "lab-equity", "aria-label": "Equity and drawdown up to the replay clock" });
    this.status = h("span", { class: "lab-when mono", "aria-live": "polite" });
    this.recorder = h("div", { class: "lab-recorder-body" });
    this.tbody = h("tbody");
    this.tableNote = h("small");
    const transport = h(
      "div",
      { class: "lab-transport" },
      h("button", { type: "button", title: "Back to the start", "aria-label": "Back to the start", text: "⏮", onclick: () => this.jump(0) }),
      h("button", { type: "button", title: "One decision back", "aria-label": "One decision back", text: "◀", onclick: () => this.jump(this.k - 1) }),
      this.playButton,
      h("button", { type: "button", title: "One decision on", "aria-label": "One decision on", text: "▶", onclick: () => this.jump(this.k + 1) }),
      h("button", { type: "button", text: "Next trade", onclick: () => this.nextTrade() }),
      this.speed,
      this.scrub,
      this.status,
    );
    clear(
      this.root,
      h(
        "div",
        { class: "lab-kpis" },
        k("k-clock", "Replay clock (UTC)", "clock"),
        k("k-eq", "Equity"),
        k("k-net", "Result so far"),
        k("k-trades", "Trades closed"),
        k("k-win", "Win rate"),
        k("k-dd", "Worst drawdown"),
        k("k-exp", "Time in a position"),
      ),
      h(
        "div",
        { class: "lab-replay" },
        h(
          "section",
          { class: "lab-panel" },
          h("h2", null, `${m.coinName(this.symbol)}, 15-minute bars `, h("small", { id: "win-note" })),
          this.price,
          h(
            "div",
            { class: "lab-legend" },
            h("span", null, h("i", { class: "key stop" }), "stop"),
            h("span", null, h("i", { class: "key take" }), "take-profit"),
            h("span", null, h("i", { class: "key fed" }), "Fed decision"),
            h("span", null, h("i", { class: "key rest" }), "entry refused while resting after a loss"),
            h("span", null, h("i", { class: "key clock" }), "replay clock"),
          ),
          this.overview,
          h("h2", null, "Equity and drawdown ", h("small", { text: `USDC, from ${m.fixed(this.run.equity || 100)}` })),
          this.equity,
          transport,
        ),
        h("aside", { class: "lab-panel lab-recorder", "aria-live": "polite" }, h("h2", null, "Decision ", h("small", { text: "what the rules saw" })), this.recorder),
      ),
      h(
        "section",
        { class: "lab-panel lab-log" },
        h("h2", null, "Trades ", this.tableNote),
        h(
          "div",
          { class: "lab-tablewrap" },
          h(
            "table",
            null,
            h(
              "thead",
              null,
              h("tr", null, ["#", "Side", "Opened", "Closed", "Held", "Ended by"].map((t) => h("th", { text: t })), ["Entry → exit", "Result", "R"].map((t) => h("th", { class: "r", text: t }))),
            ),
            this.tbody,
          ),
        ),
        h(
          "div",
          { class: "lab-actions" },
          h("button", { type: "button", text: "Earlier trades", onclick: () => this.shiftTable(-TABLE_ROWS) }),
          h("button", { type: "button", text: "Later trades", onclick: () => this.shiftTable(TABLE_ROWS) }),
        ),
      ),
    );
    this.playButton.addEventListener("click", () => (this.playing ? this.pause() : this.play()));
    this.speed.addEventListener("change", () => {
      this.acc = 0;
    });
    this.scrub.addEventListener("input", () => {
      this.pause();
      this.jump(Number(this.scrub.value));
    });
    this.overview.addEventListener("click", (event) => {
      const box = this.overview.getBoundingClientRect();
      const share = Math.min(1, Math.max(0, (event.clientX - box.left - 8) / Math.max(1, box.width - 16)));
      this.pause();
      this.seekMs(this.run.from_ms + share * (this.run.to_ms - this.run.from_ms));
    });
    window.addEventListener("resize", this.onResize);
    this.root.addEventListener("keydown", this.onKey);
    this.root.tabIndex = -1;
  }

  async start() {
    this.build();
    clear(this.recorder, h("p", { class: "lab-note", text: "Loading the run." }));
    const span = [this.run.from_ms, this.run.to_ms];
    try {
      const [trades, days, events] = await Promise.all([
        this.run.trades_kept ? lab.trades(this.run.id) : Promise.resolve({ trades: [] }),
        lab.bars("1d", span[0] - m.DAY, span[1] + m.DAY, this.symbol),
        lab.events(span[0] - 7 * m.DAY, span[1] + 7 * m.DAY),
      ]);
      this.trades = m.prepareTrades(trades.trades);
      this.ledger = new m.Ledger(this.trades, Number(this.run.equity || 100), this.run.from_ms);
      this.days = days.bars;
      this.fomc = events.fomc;
    } catch (error) {
      clear(this.recorder, h("p", { class: "lab-error", role: "alert", text: errorText(error) }));
      return;
    }
    this.jump(0);
  }

  destroy() {
    this.pause();
    window.removeEventListener("resize", this.onResize);
    this.root.removeEventListener("keydown", this.onKey);
    this.destroyed = true;
  }

  key(event) {
    if (event.target && ["INPUT", "SELECT", "TEXTAREA", "BUTTON"].includes(event.target.tagName)) return;
    if (event.key === " ") {
      event.preventDefault();
      if (this.playing) this.pause();
      else this.play();
    } else if (event.key === "ArrowRight") {
      event.preventDefault();
      this.jump(this.k + 1);
    } else if (event.key === "ArrowLeft") {
      event.preventDefault();
      this.jump(this.k - 1);
    }
  }

  // ------------------------------------------------------------------ the clock
  jump(k) {
    this.k = Math.max(0, Math.min(this.slots - 1, Math.round(k)));
    this.tableShift = 0;
    this.ensure(this.clock());
    this.render();
  }

  seekMs(ms) {
    this.jump((ms - this.first) / this.interval);
  }

  nextTrade() {
    this.pause();
    const k = m.lastAtOrBefore(this.trades, this.clock(), "opened_ms");
    const next = this.trades[k + 1];
    if (next) this.seekMs(next.opened_ms);
  }

  play() {
    if (this.k >= this.slots - 1) this.jump(0);
    this.playing = true;
    this.playButton.textContent = "Pause";
    this.acc = 0;
    this.timer = setInterval(() => this.tick(), TICK_MS);
  }

  pause() {
    this.playing = false;
    clearInterval(this.timer);
    this.timer = null;
    if (this.playButton) this.playButton.textContent = "Play";
  }

  tick() {
    this.acc += ((Number(this.speed.value) / 1000) * TICK_MS) / this.interval;
    const steps = Math.floor(this.acc);
    if (!steps) return;
    const target = Math.min(this.slots - 1, this.k + steps);
    const ms = this.first + target * this.interval;
    if (!this.ready(ms)) {
      this.acc = Math.min(this.acc, 1); // wait for the week ahead without running up a debt of steps
      this.ensure(ms);
      this.status.textContent = "Loading the next week…";
      return;
    }
    this.acc -= steps;
    this.k = target;
    this.ensure(this.clock());
    this.render();
    if (this.k >= this.slots - 1) this.pause();
  }

  // ------------------------------------------------------------------ a week at a time
  needed(ms) {
    const index = m.chunkOf(ms, this.run.from_ms);
    const before = m.chunkOf(Math.max(this.run.from_ms, ms - LOOKBACK), this.run.from_ms);
    return [...new Set([before, index])];
  }

  ready(ms) {
    return this.needed(ms).every((index) => {
      const chunk = this.chunks.get(index);
      return chunk && chunk.state !== "loading";
    });
  }

  ensure(ms) {
    const ahead = m.chunkOf(Math.min(this.run.to_ms - 1, ms + 2 * m.DAY), this.run.from_ms);
    for (const index of [...this.needed(ms), ahead]) this.load(index);
  }

  load(index) {
    if (this.chunks.has(index)) return;
    const [start, end] = m.chunkRange(index, this.run.from_ms, this.run.to_ms);
    if (start >= end) return;
    const chunk = { state: "loading", bars: [], decisions: [] };
    this.chunks.set(index, chunk);
    // The first week also brings the bars before the start, so the chart is full from the first decision.
    Promise.all([lab.bars("15m", index === 0 ? start - LOOKBACK : start, end, this.symbol), this.logged ? lab.decisions(this.run.id, start, end) : Promise.resolve({ decisions: [] })])
      .then(([bars, decisions]) => {
        chunk.bars = bars.bars;
        chunk.decisions = decisions.decisions;
        chunk.state = "ready";
      })
      .catch((error) => {
        chunk.state = "failed";
        chunk.error = error;
      })
      .finally(() => {
        if (!this.destroyed && this.needed(this.clock()).includes(index)) this.render();
      });
  }

  barsBefore(ms) {
    const out = [];
    for (const index of this.needed(ms)) {
      const chunk = this.chunks.get(index);
      if (chunk && chunk.state === "ready") for (const bar of chunk.bars) if (bar[0] < ms && bar[0] >= ms - LOOKBACK) out.push(bar);
    }
    return out.sort((a, b) => a[0] - b[0]);
  }

  decisionAt(ms) {
    const chunk = this.chunks.get(m.chunkOf(ms, this.run.from_ms));
    if (!chunk || chunk.state === "loading") return { state: "loading" };
    if (chunk.state === "failed") return { state: "failed", error: chunk.error };
    const k = m.lastAtOrBefore(chunk.decisions, ms, "t");
    return k >= 0 && chunk.decisions[k].t > ms - this.interval ? { state: "ready", decision: chunk.decisions[k] } : { state: "ready", decision: null };
  }

  refusedBetween(from, to) {
    const out = [];
    for (const index of this.needed(to)) {
      const chunk = this.chunks.get(index);
      if (chunk && chunk.state === "ready") for (const d of chunk.decisions) if (d.t >= from && d.t < to && d.action === "COOLDOWN") out.push(d.t);
    }
    return out;
  }

  // ------------------------------------------------------------------ drawing
  render() {
    if (this.destroyed) return;
    const now = this.clock();
    const bars = this.barsBefore(now);
    const mark = bars.length ? bars[bars.length - 1][4] : undefined;
    const state = this.ledger.at(now, mark);
    const curve = m.curveUpTo(this.run.curve || [], now);
    this.scrub.value = String(this.k);
    this.status.textContent = `${(this.k + 1).toLocaleString("en-US")} of ${this.slots.toLocaleString("en-US")} decisions, ${m.intervalText(this.interval / 1000)}`;
    this.kpis(now, state, curve);
    this.drawPrice(now, bars);
    this.drawOverview(now);
    this.drawEquity(now, state, curve);
    this.drawRecorder(now, state, mark);
    this.drawTable(now, state);
  }

  kpis(now, state, curve) {
    const set = (id, text, cls) => {
      const el = this.root.querySelector(`#${id}`);
      el.textContent = text;
      el.className = cls || "";
    };
    const start = Number(this.run.equity || 100);
    set("k-clock", m.utcMinute(now));
    set("k-eq", m.fixed(state.equity));
    set("k-net", `${m.signed(state.equity - start)} USDC`, m.tone(state.equity - start));
    set("k-trades", `${state.closed} of ${this.trades.length}`);
    set("k-win", state.closed ? m.share(state.wins / state.closed) : "–");
    const worst = Math.max(curve.worst, state.worst);
    set("k-dd", worst > 0 ? `${m.MINUS}${m.fixed(worst)} USDC` : "0.00", worst > 0 ? "loss" : "");
    set("k-exp", m.share(state.exposure));
  }

  drawPrice(now, bars) {
    const [ctx, w, hgt] = fit(this.price);
    const c = colours();
    const show = w < 600 ? 96 : 192;
    const view = bars.slice(-show);
    const note = this.root.querySelector("#win-note");
    if (!view.length) {
      note.textContent = "";
      ctx.fillStyle = c.ink3;
      ctx.font = MONO;
      ctx.fillText(this.ready(now) ? "No bars in this window." : "Loading bars…", 12, 24);
      return;
    }
    const firstMs = view[0][0];
    note.textContent = `${m.utcShort(firstMs)} to ${m.utcShort(now)}`;
    const right = 66;
    const top = 12;
    const bottom = 22;
    const plotW = w - right - 8;
    const plotH = hgt - top - bottom;
    const slot = plotW / show;
    const offset = show - view.length;
    const x = (i) => 8 + (i + offset) * slot + slot / 2;
    const xAt = (ms) => 8 + (offset + (ms - firstMs) / m.MIN15) * slot;
    const live = this.trades.filter((t) => t.opened_ms <= now && t.closed_ms > firstMs);
    let lo = Infinity;
    let hi = -Infinity;
    for (const b of view) {
      lo = Math.min(lo, b[3]);
      hi = Math.max(hi, b[2]);
    }
    for (const t of live) for (const level of [t.stop, t.take]) if (level != null) {
      lo = Math.min(lo, level);
      hi = Math.max(hi, level);
    }
    const span = hi - lo || 1;
    lo -= span * 0.06;
    hi += span * 0.06;
    const y = (p) => top + ((hi - p) / (hi - lo)) * plotH;
    const open = live.find((t) => t.closed_ms > now);
    const tags = open ? [open.stop, open.take].filter((v) => v != null).map(y) : [];
    ctx.font = MONO;
    ctx.textBaseline = "middle";
    for (let i = 0; i <= 4; i++) {
      const p = lo + ((hi - lo) * i) / 4;
      if (tags.some((at) => Math.abs(at - y(p)) < 12)) continue; // under the open position's tag
      ctx.strokeStyle = c.line;
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(8, y(p));
      ctx.lineTo(8 + plotW, y(p));
      ctx.stroke();
      ctx.fillStyle = c.ink3;
      ctx.textAlign = "left";
      ctx.fillText(Math.round(p).toLocaleString("en-US"), w - right + 6, y(p));
    }
    ctx.fillStyle = alpha(c.note, 0.12);
    for (const t of this.refusedBetween(firstMs, now)) ctx.fillRect(xAt(t), top, Math.max(1, (this.interval / m.MIN15) * slot), plotH);
    for (const fed of this.fomc) {
      if (fed < firstMs || fed > now) continue;
      ctx.strokeStyle = c.note;
      ctx.setLineDash([3, 3]);
      ctx.beginPath();
      ctx.moveTo(xAt(fed), top);
      ctx.lineTo(xAt(fed), top + plotH);
      ctx.stroke();
      ctx.setLineDash([]);
      ctx.fillStyle = c.note;
      ctx.fillText("Fed", xAt(fed) + 4, top + 8);
    }
    const clockX = Math.min(8 + plotW, xAt(now));
    for (const t of live) {
      const a = Math.max(8, xAt(t.opened_ms));
      const z = Math.min(clockX, xAt(t.closed_ms));
      ctx.setLineDash([5, 4]);
      ctx.lineWidth = 1.2;
      if (t.stop != null) {
        ctx.strokeStyle = c.loss;
        ctx.beginPath();
        ctx.moveTo(a, y(t.stop));
        ctx.lineTo(z, y(t.stop));
        ctx.stroke();
      }
      if (t.take != null) {
        ctx.strokeStyle = c.gain;
        ctx.beginPath();
        ctx.moveTo(a, y(t.take));
        ctx.lineTo(z, y(t.take));
        ctx.stroke();
      }
      ctx.setLineDash([]);
    }
    const body = Math.max(1, slot * 0.62);
    view.forEach(([, o, high, low, close], i) => {
      const colour = close >= o ? c.up : c.down;
      ctx.strokeStyle = colour;
      ctx.fillStyle = colour;
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(x(i), y(high));
      ctx.lineTo(x(i), y(low));
      ctx.stroke();
      const y1 = y(Math.max(o, close));
      ctx.fillRect(x(i) - body / 2, y1, body, Math.max(1, y(Math.min(o, close)) - y1));
    });
    for (const t of live) {
      if (t.opened_ms >= firstMs) {
        const xx = xAt(t.opened_ms);
        const yy = y(t.entry);
        const up = t.side === "long";
        ctx.fillStyle = c.ink;
        ctx.beginPath();
        ctx.moveTo(xx, yy + (up ? -9 : 9));
        ctx.lineTo(xx - 6, yy + (up ? 3 : -3));
        ctx.lineTo(xx + 6, yy + (up ? 3 : -3));
        ctx.closePath();
        ctx.fill();
      }
      if (t.closed_ms <= now) {
        ctx.fillStyle = t.pnl >= 0 ? c.gain : c.loss;
        ctx.beginPath();
        ctx.arc(xAt(t.closed_ms), y(t.exit), 5, 0, Math.PI * 2);
        ctx.fill();
        ctx.strokeStyle = c.paper;
        ctx.lineWidth = 1.5;
        ctx.stroke();
      }
    }
    ctx.strokeStyle = c.halo;
    ctx.lineWidth = 2;
    ctx.beginPath();
    ctx.moveTo(clockX, top - 4);
    ctx.lineTo(clockX, top + plotH);
    ctx.stroke();
    // The open position's stop and take-profit, tagged on the price axis.
    if (open) {
      ctx.textAlign = "left";
      ctx.textBaseline = "middle";
      for (const [level, colour] of [[open.stop, c.loss], [open.take, c.gain]]) {
        if (level == null) continue;
        ctx.fillStyle = colour;
        ctx.fillRect(w - right + 2, y(level) - 8, right - 4, 16);
        ctx.fillStyle = c.paper;
        ctx.fillText(Math.round(level).toLocaleString("en-US"), w - right + 6, y(level));
      }
    }
    ctx.fillStyle = c.ink3;
    ctx.textAlign = "center";
    ctx.textBaseline = "alphabetic";
    const every = Math.ceil(show / Math.max(2, Math.min(6, Math.floor(plotW / 100))));
    view.forEach((bar, i) => {
      if ((i + offset) % every === 0 && x(i) > 40) ctx.fillText(m.utcShort(bar[0]).slice(0, 11), x(i), hgt - 6);
    });
  }

  drawOverview(now) {
    const [ctx, w, hgt] = fit(this.overview);
    const c = colours();
    const from = this.run.from_ms;
    const to = this.run.to_ms;
    const x = (ms) => 8 + ((ms - from) / (to - from)) * (w - 16);
    if (this.days.length > 1) {
      let lo = Infinity;
      let hi = -Infinity;
      for (const d of this.days) {
        lo = Math.min(lo, d[4]);
        hi = Math.max(hi, d[4]);
      }
      const y = (p) => 6 + ((hi - p) / (hi - lo || 1)) * (hgt - 18);
      ctx.fillStyle = alpha(c.halo, 0.12);
      ctx.fillRect(x(Math.max(from, now - LOOKBACK)), 2, Math.max(2, x(now) - x(Math.max(from, now - LOOKBACK))), hgt - 4);
      ctx.strokeStyle = c.ink3;
      ctx.lineWidth = 1;
      ctx.beginPath();
      this.days.forEach((d, i) => (i ? ctx.lineTo(x(d[0]), y(d[4])) : ctx.moveTo(x(d[0]), y(d[4]))));
      ctx.stroke();
    }
    for (const t of this.trades) {
      ctx.fillStyle = t.pnl >= 0 ? c.gain : c.loss;
      ctx.fillRect(x(t.opened_ms) - 1, hgt - 8, 2, 6);
    }
    ctx.strokeStyle = c.halo;
    ctx.lineWidth = 2;
    ctx.beginPath();
    ctx.moveTo(x(now), 0);
    ctx.lineTo(x(now), hgt);
    ctx.stroke();
  }

  drawEquity(now, state, curve) {
    const [ctx, w, hgt] = fit(this.equity);
    const c = colours();
    const all = (this.run.curve || []).map(([t, v]) => Number(v));
    const start = Number(this.run.equity || 100);
    let lo = Math.min(start, ...all, state.equity);
    let hi = Math.max(start, ...all, state.equity);
    const span = hi - lo || 1;
    lo -= span * 0.1;
    hi += span * 0.1;
    const right = 66;
    const from = this.run.from_ms;
    const to = this.run.to_ms;
    const x = (ms) => 8 + ((ms - from) / (to - from)) * (w - right - 8);
    const y = (v) => 10 + ((hi - v) / (hi - lo)) * (hgt - 24);
    ctx.font = MONO;
    ctx.textBaseline = "middle";
    for (const v of [lo + span * 0.1, start, hi - span * 0.1]) {
      if (v !== start && Math.abs(y(v) - y(start)) < 14) continue; // too near the start's line to read
      ctx.strokeStyle = v === start ? c.lineStrong : c.line;
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(8, y(v));
      ctx.lineTo(w - right, y(v));
      ctx.stroke();
      ctx.fillStyle = c.ink3;
      ctx.textAlign = "left";
      ctx.fillText(m.fixed(v), w - right + 6, y(v));
    }
    const points = [...curve.points, [now, state.equity]];
    ctx.fillStyle = alpha(c.loss, 0.16);
    let peak = -Infinity;
    for (let i = 0; i < points.length - 1; i++) {
      peak = Math.max(peak, points[i][1]);
      if (peak > points[i][1]) ctx.fillRect(x(points[i][0]), y(peak), Math.max(1, x(points[i + 1][0]) - x(points[i][0])), y(points[i][1]) - y(peak));
    }
    ctx.strokeStyle = c.ink;
    ctx.lineWidth = 1.6;
    ctx.beginPath();
    points.forEach(([t, v], i) => (i ? ctx.lineTo(x(t), y(v)) : ctx.moveTo(x(t), y(v))));
    ctx.stroke();
    ctx.strokeStyle = c.halo;
    ctx.lineWidth = 2;
    ctx.beginPath();
    ctx.moveTo(x(now), 4);
    ctx.lineTo(x(now), hgt - 4);
    ctx.stroke();
    ctx.fillStyle = c.ink3;
    ctx.textBaseline = "alphabetic";
    ctx.textAlign = "left";
    ctx.fillText(m.utcDay(from), 8, hgt - 2);
    ctx.textAlign = "right";
    ctx.fillText(m.utcDay(to), w - right, hgt - 2);
  }

  drawRecorder(now, state, mark) {
    const parts = [h("p", { class: "lab-rec-time mono", text: `${m.utcMinute(now)} UTC` })];
    const found = this.logged ? this.decisionAt(now) : { state: "none" };
    if (found.state === "none") parts.push(h("p", { class: "lab-note", text: "This run kept no decision log, so only its trades are shown. Queue a replay of these settings to see every decision." }));
    else if (found.state === "loading") parts.push(h("p", { class: "lab-note", text: "Loading this week's decisions…" }));
    else if (found.state === "failed") parts.push(h("p", { class: "lab-error", role: "alert", text: errorText(found.error) }));
    else if (!found.decision) parts.push(h("p", { class: "lab-note", text: "No decision at this moment: the market data had a gap here." }));
    else {
      const d = found.decision;
      const said = m.verdict(d);
      parts.push(
        h("p", { class: `lab-verdict ${said.tone}`.trim(), text: said.text }),
        h("h3", { text: "Strategy rules" }),
        h(
          "ul",
          { class: "lab-checks" },
          (d.checks || []).map(([id, ok, value]) =>
            h(
              "li",
              null,
              h("span", { class: `mark ${ok === true ? "ok" : ok === false ? "no" : "na"}`, "aria-label": ok === true ? "passed" : ok === false ? "failed" : "not judged", text: ok === true ? "✓" : ok === false ? "✕" : "–" }),
              h("span", { text: m.checkName(id) }),
              h("span", { class: "v", text: m.checkValue(id, value) }),
            ),
          ),
        ),
        h("h3", { text: "Market at this decision" }),
        h("dl", { class: "lab-feats" }, m.marketRows(d).map(([k, v]) => h("div", null, h("dt", { text: k }), h("dd", { text: v })))),
      );
    }
    const open = state.open;
    const position = open
      ? [
          ["Side", open.side],
          ["Size", `${open.quantity} ${this.symbol}`],
          ["Entry", m.price(open.entry)],
          ["Stop", m.price(open.stop)],
          ["Take-profit", open.take == null ? "none" : m.price(open.take)],
          ["Open result", mark === undefined ? "–" : `${m.signed(state.unrealized)} USDC`],
        ]
      : [["Side", "flat"]];
    parts.push(h("h3", { text: "Position" }), h("dl", { class: "lab-feats" }, position.map(([k, v]) => h("div", null, h("dt", { text: k }), h("dd", { text: v })))));
    const events = this.ledger.recent(now);
    parts.push(
      h("h3", { text: "What happened" }),
      h(
        "ul",
        { class: "lab-ticker" },
        events.length
          ? events.map((e) =>
              h(
                "li",
                { class: e.kind },
                h("span", { class: "mono", text: m.utcShort(e.t) }),
                h("span", { text: e.exit ? `${REASONS[e.trade.reason] || e.trade.reason}: ${m.signed(e.trade.pnl)} USDC` : `Entered ${e.trade.side} at ${m.price(e.trade.entry)}` }),
              ),
            )
          : null,
      ),
      events.length ? null : h("p", { class: "lab-note", text: "No trade yet. Press Play." }),
    );
    clear(this.recorder, parts);
  }

  shiftTable(by) {
    this.tableShift += by;
    this.tableKey = "";
    this.drawTable(this.clock(), this.ledger.at(this.clock()));
  }

  drawTable(now, state) {
    const total = this.trades.length;
    const anchor = Math.max(0, state.reached - 12);
    const first = Math.max(0, Math.min(Math.max(0, total - TABLE_ROWS), anchor + this.tableShift));
    const open = state.open ? state.open.i : -1;
    const key = `${first}:${state.reached}:${open}`;
    if (key === this.tableKey) return;
    this.tableKey = key;
    if (!total) {
      this.tableNote.textContent = this.run.trades_kept === 0 ? "this run kept no trades" : "no trades";
      clear(this.tbody);
      return;
    }
    const shown = this.trades.slice(first, first + TABLE_ROWS);
    this.tableNote.textContent = `${first + 1} to ${first + shown.length} of ${total.toLocaleString("en-US")}; ${state.reached} reached. Select one to move the clock to its entry.`;
    clear(
      this.tbody,
      shown.map((t) => {
        const cls = t.opened_ms > now ? "ahead" : t.i === open ? "current" : null;
        const go = () => {
          this.pause();
          this.seekMs(t.opened_ms);
        };
        return h(
          "tr",
          { class: cls, tabindex: 0, onclick: go, onkeydown: (e) => e.key === "Enter" && go() },
          h("td", { class: "mono", text: String(t.i + 1) }),
          h("td", null, pill(t.side, t.side)),
          h("td", { class: "mono", text: m.utcShort(t.opened_ms) }),
          h("td", { class: "mono", text: m.utcShort(t.closed_ms) }),
          h("td", { class: "mono", text: m.held(t.closed_ms - t.opened_ms) }),
          h("td", { text: REASONS[t.reason] || t.reason }),
          h("td", { class: "r mono", text: `${m.price(t.entry)} → ${m.price(t.exit)}` }),
          h("td", { class: `r mono ${m.tone(t.pnl)}`, text: m.signed(t.pnl) }),
          h("td", { class: "r mono", text: t.r == null ? "–" : m.signed(t.r) }),
        );
      }),
    );
  }
}
