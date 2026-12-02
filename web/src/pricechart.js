// The price chart, drawn by TradingView's Lightweight Charts: candles, volume, the indicators the
// reader turns on, and on top of them what the agent did: its entries and exits, the round trips,
// the open position's stop and target, and every check that led to no trade. Built from DOM and
// canvas calls only, so the page's CSP (no inline style) holds; the library's own logo is off and
// the chart's footer credits TradingView instead.
import { sealMark } from "./seal.js";
import {
  BaselineSeries,
  CandlestickSeries,
  ColorType,
  CrosshairMode,
  HistogramSeries,
  LineSeries,
  LineStyle,
  createChart,
  createSeriesMarkers,
} from "lightweight-charts";
import { bollinger, ema, macd, rsi } from "./indicators.js";

const DAY = 86_400_000;
export const INDICATORS = [
  { id: "ema", name: "EMA 20 and 50" },
  { id: "bb", name: "Bollinger bands 20, 2" },
  { id: "volume", name: "Volume" },
  { id: "rsi", name: "RSI 14" },
  { id: "macd", name: "MACD 12, 26, 9" },
];
export const DEFAULT_INDICATORS = ["ema", "volume"];
const PANE_INDICATORS = ["rsi", "macd"]; // each in its own pane under the candles, in this order
// The account's pane never zooms in past this share of where it started, either way: a 0.1% move
// stays a small move instead of filling the pane.
const EQUITY_FLOOR = 0.02;
const BAR_PIXELS = 8; // how wide a bar is at first, before the reader zooms
const MAX_ADDED = 64; // new bars one update may add; more is a new picture
const RIGHT_BARS = 4; // empty bars after the newest one, so it is not on the axis
// The library draws times in UTC. Moved by this viewer's offset, its labels and day lines are local.
const SHIFT_S = -new Date().getTimezoneOffset() * 60;
// The open position's lines are kept in view while that stretches the candles' own price range at
// most this much; a line further off gets a label at the edge it is past.
const FIT_STRETCH = 2.5;
const LABEL_GAP = 18; // pixels two price-axis labels need between their centres
const LINE_RANK = { "Stop-loss": 0, "Take-profit": 1, Entry: 2 }; // which label gives way to which
const DOCK_BELOW = 440; // a plot narrower than this (pixels) shows a move's card across its width
const compact = new Intl.NumberFormat("en-US", { notation: "compact", maximumFractionDigits: 2 });

function toTime(ms) {
  return Math.floor(ms / 1000) + SHIFT_S;
}

export function formatPrice(value) {
  const size = Math.abs(value);
  const digits = size >= 1 || value === 0 ? 2 : 4;
  return value.toLocaleString("en-US", { minimumFractionDigits: digits, maximumFractionDigits: digits });
}

function signedPercent(value) {
  return `${value < 0 ? "−" : "+"}${Math.abs(value).toFixed(2)}%`;
}

// A colour from the page's tokens with some transparency. Tokens are #rrggbb or rgb()/rgba().
function fade(color, alpha) {
  const hex = /^#([0-9a-f]{6})$/i.exec(color);
  if (hex) {
    const value = parseInt(hex[1], 16);
    return `rgba(${value >> 16}, ${(value >> 8) & 255}, ${value & 255}, ${alpha})`;
  }
  const rgb = /^rgba?\(([^)]+)\)$/i.exec(color);
  if (rgb) {
    const [r, g, b] = rgb[1].split(",").map((part) => part.trim());
    return `rgba(${r}, ${g}, ${b}, ${alpha})`;
  }
  return color;
}

// The page's own colours, read again when the theme changes.
function palette(root) {
  const css = getComputedStyle(root);
  const token = (name, fallback) => css.getPropertyValue(name).trim() || fallback;
  return {
    up: token("--candle-up", "#4fc28c"),
    down: token("--candle-down", "#e8577a"),
    fast: token("--ema-fast", "#c9a24a"),
    slow: token("--ema-slow", "#7f95d6"),
    third: token("--ind-3", "#6fb3c9"),
    ink: token("--ink", "#f3f1ed"),
    ink2: token("--ink-2", "#c4c0b9"),
    ink3: token("--ink-3", "#938f88"),
    line: token("--line", "#2a2a28"),
    lineStrong: token("--line-strong", "#3a3936"),
    raised: token("--raised", "#262624"),
    paper: token("--paper", "#141413"),
    gain: token("--gain", "#4fc28c"),
    loss: token("--loss", "#e8577a"),
    halo: token("--halo", "#eb6a33"),
    sans: token("--sans", "sans-serif"),
  };
}

function node(tag, className, text) {
  const made = document.createElement(tag);
  if (className) made.className = className;
  if (text !== undefined) made.textContent = text;
  return made;
}

// The newest bar at or before `ms`, by binary search. -1 before the first.
function barAt(rows, ms) {
  let low = 0;
  let high = rows.length - 1;
  if (!rows.length || ms < rows[0][0]) return -1;
  while (low < high) {
    const middle = (low + high + 1) >> 1;
    if (rows[middle][0] <= ms) low = middle;
    else high = middle - 1;
  }
  return low;
}

/**
 * Makes the chart in `holder` and returns its controls. Nothing is drawn until `setModel`.
 * model: { candles, periodMs, label, key, trades, marks, checks, position, last, selected }
 * `candles` are [openMs, open, high, low, close, volume?], oldest first. `key` names the series
 * (source and length) so each keeps its own zoom and scroll.
 */
export function createPriceChart(holder, { onSelect, indicators = DEFAULT_INDICATORS, equity = false } = {}) {
  const root = document.documentElement;
  let colors = palette(root);
  let shown = new Set(indicators);
  let model = null;
  let rows = [];
  let lines = {}; // indicator values, by name, as long as `rows`
  let chart = null;
  let series = {};
  let markers = null;
  let paneTitles = []; // the names of the panes under the candles
  let equityStart = null; // the dashed line at the account's starting value
  let priceLines = [];
  let unlabelled = []; // position lines whose axis label gave way to another: { price, title, color }
  let drawn = []; // the moves on the chart now: { key, kind }
  let inView = []; // the same moves, whole: what a pointer can land on
  let hovered = null; // the move the card under the pointer describes
  let pinned = false; // a tap opened the card: it stays until the next tap
  let pointer = "mouse"; // what last pressed on the chart: a finger gets no "click" hint
  const ranges = new Map(); // the visible bars of each series the reader has looked at
  let selected = null;

  const legend = node("div", "chart-legend");
  legend.setAttribute("aria-hidden", "true");
  const latestButton = node("button", "chart-latest", "Latest");
  latestButton.type = "button";
  latestButton.hidden = true;
  latestButton.addEventListener("click", () => controls.latest());
  // The card that says what a move was, next to it, while the pointer is on it (or after a tap).
  const tip = node("div", "chart-tip");
  tip.hidden = true;
  tip.setAttribute("aria-hidden", "true"); // the decisions list says the same in text

  // ---- What is drawn over the candles: bands, round trips, extremes, checks and the halo.
  const overlay = {
    chart: null,
    series: null,
    request: () => {},
    attached({ chart: owner, series: candles, requestUpdate }) {
      overlay.chart = owner;
      overlay.series = candles;
      overlay.request = requestUpdate;
    },
    detached() {
      overlay.chart = null;
      overlay.series = null;
    },
    paneViews() {
      return views;
    },
  };
  const view = (z, draw) => ({ zOrder: () => z, renderer: () => ({ draw: (target) => target.useMediaCoordinateSpace(draw) }) });
  const views = [view("bottom", drawBands), view("normal", drawTrips), view("top", drawTop)];

  // An exact moment on the time axis, between bars if it falls inside one.
  function xAt(ms) {
    const index = barAt(rows, ms);
    if (index < 0 || !overlay.chart) return null;
    const logical = index + (ms - rows[index][0]) / model.periodMs - 0.5;
    return overlay.chart.timeScale().logicalToCoordinate(logical);
  }

  function yAt(price) {
    return overlay.series ? overlay.series.priceToCoordinate(price) : null;
  }

  function drawBands({ context, mediaSize }) {
    const held = model && model.position;
    if (!held) return;
    const left = Math.max(0, held.openedMs ? (xAt(held.openedMs) ?? 0) : 0);
    const entry = yAt(held.entry);
    if (entry === null) return;
    const band = (level, color) => {
      const edge = yAt(level);
      if (edge === null) return;
      context.fillStyle = color;
      context.fillRect(left, Math.min(entry, edge), mediaSize.width - left, Math.abs(edge - entry));
    };
    if (held.stop !== null) band(held.stop, fade(colors.loss, 0.045));
    if (held.take !== null) band(held.take, fade(colors.gain, 0.045));
  }

  function drawTrips({ context }) {
    if (!model) return;
    context.lineWidth = 1.25;
    context.setLineDash([4, 3]);
    model.trades.forEach((trade) => {
      const points = [xAt(trade.entry.ms), yAt(trade.entry.price), xAt(trade.exit.ms), yAt(trade.exit.price)];
      if (points.some((value) => value === null)) return;
      context.strokeStyle = trade.win === null ? colors.ink3 : trade.win ? colors.gain : colors.loss;
      context.beginPath();
      context.moveTo(points[0], points[1]);
      context.lineTo(points[2], points[3]);
      context.stroke();
    });
    context.setLineDash([]);
    // The highest and lowest price in view, named where they are.
    const range = overlay.chart && overlay.chart.timeScale().getVisibleLogicalRange();
    if (!range || !rows.length) return;
    const from = Math.max(0, Math.ceil(range.from));
    const to = Math.min(rows.length - 1, Math.floor(range.to));
    if (to <= from) return;
    let top = from;
    let bottom = from;
    for (let index = from; index <= to; index += 1) {
      if (rows[index][2] > rows[top][2]) top = index;
      if (rows[index][3] < rows[bottom][3]) bottom = index;
    }
    context.font = `500 11px ${colors.sans}`;
    context.fillStyle = colors.ink2;
    context.strokeStyle = colors.lineStrong;
    context.lineWidth = 1;
    [[top, rows[top][2], -1], [bottom, rows[bottom][3], 1]].forEach(([index, value, below]) => {
      const x = overlay.chart.timeScale().logicalToCoordinate(index);
      const y = yAt(value);
      if (x === null || y === null) return;
      const width = overlay.chart.timeScale().width();
      const toRight = x < width / 2;
      const reach = x + (toRight ? 14 : -14);
      context.beginPath();
      context.moveTo(x, y);
      context.lineTo(reach, y);
      context.stroke();
      context.textAlign = toRight ? "left" : "right";
      context.textBaseline = below > 0 ? "top" : "bottom";
      context.fillText(formatPrice(value), reach + (toRight ? 3 : -3), y + (below > 0 ? -5 : 5));
    });
  }

  function drawTop({ context, mediaSize }) {
    if (!model) return;
    // Each check that led to no trade, as a tick along the bottom.
    context.fillStyle = colors.lineStrong;
    model.checks.forEach((ms) => {
      const x = xAt(ms);
      if (x !== null && x >= 0 && x <= mediaSize.width) context.fillRect(x - 0.75, mediaSize.height - 7, 1.5, 6);
    });
    drawLevelHints(context, mediaSize);
    // A thin ring round the move under the pointer, unless it is the one being read.
    const over = hovered === null || hovered === selected ? null : model.marks.find((item) => item.key === hovered);
    const at = over ? centre(over) : null;
    if (at) {
      context.strokeStyle = colors.ink2;
      context.lineWidth = 1.5;
      context.beginPath();
      context.arc(at.x, at.y, 10, 0, Math.PI * 2);
      context.stroke();
    }
    // The halo round the move being read.
    const mark = selected === null ? null : model.marks.find((item) => item.key === selected);
    const x = mark ? xAt(Math.floor(mark.ms / model.periodMs) * model.periodMs + model.periodMs / 2) : null;
    const y = mark ? yAt(mark.price) : null;
    if (x === null || y === null) return;
    context.strokeStyle = colors.ink;
    context.lineWidth = 2;
    context.beginPath();
    context.arc(x, y, 11, 0, Math.PI * 2);
    context.stroke();
  }

  // A small label, for the position lines the axis cannot name: the card's own ground with an edge in
  // the line's colour, so it reads in the light theme as in the dark.
  function tag(context, text, x, y, color, alignRight) {
    context.font = `600 11px ${colors.sans}`;
    const width = context.measureText(text).width + 12;
    const left = alignRight ? x - width : x;
    context.fillStyle = colors.paper;
    context.strokeStyle = color;
    context.lineWidth = 1;
    context.beginPath();
    if (context.roundRect) context.roundRect(left + 0.5, y + 0.5, width - 1, 17, 4);
    else context.rect(left + 0.5, y + 0.5, width - 1, 17);
    context.fill();
    context.stroke();
    context.fillStyle = color;
    context.textAlign = "left";
    context.textBaseline = "middle";
    context.fillText(text, left + 6, y + 9.5);
  }

  // The open position's lines that cannot be seen or named: past the top or bottom of the view, a
  // label at that edge says which and where; one whose axis label gave way is named at the left.
  function drawLevelHints(context, mediaSize) {
    const held = model.position;
    if (!held) return;
    // On a narrow chart the legend spans the top: the labels start under it.
    let top = mediaSize.width < DOCK_BELOW ? legend.offsetHeight + 14 : 8;
    let bottom = mediaSize.height - 48; // above the "Latest" button and the checks
    [[held.stop, "Stop-loss", colors.loss], [held.take, "Take-profit", colors.gain], [held.entry, "Entry", colors.ink2]].forEach(([level, name, color]) => {
      if (level === null || level === undefined || !Number.isFinite(level)) return;
      const y = yAt(level);
      if (y === null || (y >= 0 && y <= mediaSize.height)) return;
      const above = y < 0;
      tag(context, `${above ? "↑" : "↓"} ${name} ${formatPrice(level)}`, mediaSize.width - 8, above ? top : bottom - 18, color, true);
      if (above) top += 22;
      else bottom -= 22;
    });
    unlabelled.forEach((line) => {
      const y = yAt(line.price);
      if (y !== null && y >= 9 && y <= mediaSize.height - 9) tag(context, line.title, 8, y - 9, line.color, false);
    });
  }

  // The position lines past the top or bottom of the candles' pane, by name.
  function offscreenLevels() {
    const held = model && model.position;
    if (!held || !chart) return [];
    const height = chart.panes()[0].getHeight();
    return [["Stop-loss", held.stop], ["Take-profit", held.take], ["Entry", held.entry]]
      .filter(([, level]) => level !== null && level !== undefined && Number.isFinite(level))
      .filter(([, level]) => {
        const y = yAt(level);
        return y !== null && (y < 0 || y > height);
      })
      .map(([name]) => name);
  }

  // Keeps the open position's entry, stop and target in the autoscaled range, most important first,
  // while each still leaves the candles at least 1 / FIT_STRETCH of the height.
  function fitLevels(info) {
    const held = model && model.position;
    if (!info || !info.priceRange || !held) return info;
    let { minValue: low, maxValue: high } = info.priceRange;
    const room = Math.max(high - low, Math.abs(high) * 1e-4) * FIT_STRETCH;
    [held.stop, held.take, held.entry].forEach((level) => {
      if (level === null || level === undefined || !Number.isFinite(level)) return;
      const nextLow = Math.min(low, level);
      const nextHigh = Math.max(high, level);
      if (nextHigh - nextLow <= room) {
        low = nextLow;
        high = nextHigh;
      }
    });
    return { ...info, priceRange: { minValue: low, maxValue: high } };
  }

  // Two labels on the price axis must not sit on each other. The last price keeps its label; then
  // the stop, the target and the entry, each giving way to one already there.
  function tidyLabels() {
    placePaneTitles();
    unlabelled = [];
    if (!priceLines.length || !rows.length || !series.candles) return;
    const taken = [];
    const last = yAt(rows[rows.length - 1][4]);
    if (last !== null) taken.push(last);
    [...priceLines].sort((a, b) => LINE_RANK[a.options().title] - LINE_RANK[b.options().title]).forEach((line) => {
      const options = line.options();
      const y = yAt(options.price);
      const clash = y !== null && taken.some((other) => Math.abs(other - y) < LABEL_GAP);
      if (options.axisLabelVisible === clash) line.applyOptions({ axisLabelVisible: !clash });
      if (clash) unlabelled.push({ price: options.price, title: options.title, color: options.color });
      else if (y !== null) taken.push(y);
    });
    overlay.request();
  }

  // ---- Building the chart.
  function options() {
    return {
      autoSize: true,
      layout: {
        background: { type: ColorType.Solid, color: "transparent" },
        textColor: colors.ink3,
        fontFamily: colors.sans,
        fontSize: 12,
        attributionLogo: false,
        panes: { separatorColor: colors.line, separatorHoverColor: colors.lineStrong, enableResize: true },
      },
      grid: { vertLines: { visible: false }, horzLines: { color: fade(colors.line, 0.7) } },
      rightPriceScale: { borderColor: colors.line, scaleMargins: { top: 0.14, bottom: shown.has("volume") ? 0.2 : 0.08 } },
      timeScale: {
        borderColor: colors.line,
        timeVisible: model ? model.periodMs < DAY : true,
        secondsVisible: false,
        rightOffset: RIGHT_BARS,
        barSpacing: BAR_PIXELS,
        minBarSpacing: 1.5,
      },
      crosshair: {
        mode: CrosshairMode.Normal,
        vertLine: { color: colors.lineStrong, labelBackgroundColor: colors.raised },
        horzLine: { color: colors.lineStrong, labelBackgroundColor: colors.raised },
      },
      localization: { priceFormatter: formatPrice },
      // A sideways drag on a phone pans; an up-and-down one still scrolls the page.
      handleScroll: { vertTouchDrag: false },
    };
  }

  function build() {
    if (chart) chart.remove();
    holder.replaceChildren();
    chart = createChart(holder, options());
    holder.append(legend, latestButton, tip);
    series = {};
    equityStart = null;
    const quiet = { lastValueVisible: false, priceLineVisible: false, crosshairMarkerVisible: false };
    series.candles = chart.addSeries(CandlestickSeries, {
      upColor: colors.up,
      downColor: colors.down,
      wickUpColor: colors.up,
      wickDownColor: colors.down,
      borderVisible: false,
      autoscaleInfoProvider: (original) => fitLevels(original()),
    });
    series.candles.attachPrimitive(overlay);
    markers = createSeriesMarkers(series.candles, []);
    if (shown.has("volume")) {
      series.volume = chart.addSeries(HistogramSeries, { ...quiet, priceScaleId: "volume", priceFormat: { type: "volume" } });
      chart.priceScale("volume").applyOptions({ scaleMargins: { top: 0.82, bottom: 0 }, visible: false });
    }
    if (shown.has("ema")) {
      series.fast = chart.addSeries(LineSeries, { ...quiet, color: colors.fast, lineWidth: 1 });
      series.slow = chart.addSeries(LineSeries, { ...quiet, color: colors.slow, lineWidth: 1 });
    }
    if (shown.has("bb")) {
      const band = { ...quiet, color: fade(colors.ink3, 0.75), lineWidth: 1 };
      series.bbUpper = chart.addSeries(LineSeries, band);
      series.bbMiddle = chart.addSeries(LineSeries, { ...band, lineStyle: LineStyle.Dashed });
      series.bbLower = chart.addSeries(LineSeries, band);
    }
    let pane = 0;
    PANE_INDICATORS.filter((id) => shown.has(id)).forEach((id) => {
      pane += 1;
      if (id === "rsi") {
        series.rsi = chart.addSeries(LineSeries, {
          lastValueVisible: true,
          priceLineVisible: false,
          color: colors.third,
          lineWidth: 1,
          autoscaleInfoProvider: () => ({ priceRange: { minValue: 0, maxValue: 100 } }),
        }, pane);
        [70, 30].forEach((price) => series.rsi.createPriceLine({ price, color: colors.lineStrong, lineStyle: LineStyle.Dashed, lineWidth: 1, axisLabelVisible: false }));
      }
      if (id === "macd") {
        series.macdHist = chart.addSeries(HistogramSeries, { ...quiet }, pane);
        series.macd = chart.addSeries(LineSeries, { ...quiet, color: colors.slow, lineWidth: 1 }, pane);
        series.macdSignal = chart.addSeries(LineSeries, { ...quiet, color: colors.fast, lineWidth: 1 }, pane);
      }
    });
    if (equity) {
      pane += 1;
      series.equity = chart.addSeries(BaselineSeries, {
        baseValue: { type: "price", price: model && Number.isFinite(model.equityBase) ? model.equityBase : 0 },
        topLineColor: colors.gain,
        topFillColor1: fade(colors.gain, 0.26),
        topFillColor2: fade(colors.gain, 0.02),
        bottomLineColor: colors.loss,
        bottomFillColor1: fade(colors.loss, 0.02),
        bottomFillColor2: fade(colors.loss, 0.26),
        lineWidth: 2,
        priceLineVisible: false,
        lastValueVisible: true,
        crosshairMarkerVisible: false,
        autoscaleInfoProvider: (original) => equityRange(original()),
      }, pane);
    }
    // L3: each pane under the candles says what it shows, at its top left.
    paneTitles = [
      ...PANE_INDICATORS.filter((id) => shown.has(id)).map((id) => INDICATORS.find((item) => item.id === id).name),
      ...(equity ? ["Account value"] : []),
    ].map((text) => node("span", "pane-title", text));
    holder.append(...paneTitles);
    chart.subscribeCrosshairMove((param) => {
      describe(param);
      hover(param);
    });
    chart.subscribeClick((param) => {
      const mark = markAt(param.point, param.hoveredObjectId);
      if (!mark) {
        pinned = false;
        hideTip();
        return;
      }
      // A finger has no hover: its first tap opens the card, a second on the same move reads it.
      const first = pointer !== "mouse" && (tip.hidden || hovered !== mark.key);
      pinned = pointer !== "mouse";
      showTip(mark);
      if (!first && onSelect) onSelect(mark.key);
    });
    chart.timeScale().subscribeVisibleLogicalRangeChange((range) => {
      if (range && model) ranges.set(model.key, range);
      latestButton.hidden = !range || range.to >= rows.length - 1 + RIGHT_BARS / 2;
      requestAnimationFrame(() => {
        placeTip();
        requestAnimationFrame(tidyLabels); // once the chart has drawn with its new scale
      });
    });
    priceLines = [];
  }

  function equityRange(range) {
    const base = model && Number.isFinite(model.equityBase) ? model.equityBase : null;
    if (base === null || base <= 0) return range;
    const pad = base * EQUITY_FLOOR;
    // With no value in view yet (the first bars of a replay), the scale is still the account's own.
    if (!range || !range.priceRange) return { priceRange: { minValue: base - pad, maxValue: base + pad } };
    return { ...range, priceRange: { minValue: Math.min(range.priceRange.minValue, base - pad), maxValue: Math.max(range.priceRange.maxValue, base + pad) } };
  }

  // The pane titles sit at the top of their panes, wherever the chart has put them.
  function placePaneTitles() {
    if (!chart || !paneTitles.length) return;
    const panes = chart.panes();
    const top = holder.getBoundingClientRect().top;
    paneTitles.forEach((label, index) => {
      const element = panes[index + 1] ? panes[index + 1].getHTMLElement() : null;
      label.hidden = !element;
      if (element) label.style.top = `${Math.round(element.getBoundingClientRect().top - top + 4)}px`;
    });
  }

  // Indicator panes take a fixed share under the candles.
  function sizePanes() {
    if (!chart) return;
    const panes = chart.panes();
    if (panes.length < 2) return;
    const height = holder.clientHeight;
    const each = Math.max(70, Math.round(height * 0.18));
    panes.slice(1).forEach((pane, index) => pane.setHeight(equity && index === panes.length - 2 ? Math.max(90, Math.round(height * 0.24)) : each));
  }

  // ---- Data.
  function point(index, value) {
    return value === null || value === undefined ? { time: toTime(rows[index][0]) } : { time: toTime(rows[index][0]), value };
  }

  function bar(index) {
    const [open, o, h, l, c, v] = rows[index];
    const item = { time: toTime(open), open: o, high: h, low: l, close: c };
    // A flat bar with no volume is a stretch with no trade (Injective's own chart): grey, not a rise.
    if (v === 0 && o === h && h === l && l === c) Object.assign(item, { color: colors.ink3, wickColor: colors.ink3 });
    return item;
  }

  function volumeBar(index) {
    const [, o, , , c, v] = rows[index];
    if (!(v > 0)) return { time: toTime(rows[index][0]) };
    return { time: toTime(rows[index][0]), value: v, color: fade(c >= o ? colors.up : colors.down, 0.22) };
  }

  function work() {
    const closes = rows.map((row) => row[4]);
    lines = {};
    if (shown.has("ema")) Object.assign(lines, { fast: ema(closes, 20), slow: ema(closes, 50) });
    if (shown.has("bb")) {
      const bands = bollinger(closes, 20, 2);
      Object.assign(lines, { bbUpper: bands.upper, bbMiddle: bands.middle, bbLower: bands.lower });
    }
    if (shown.has("rsi")) lines.rsi = rsi(closes, 14);
    if (shown.has("macd")) {
      const set = macd(closes, 12, 26, 9);
      Object.assign(lines, { macd: set.macd, macdSignal: set.signal, macdHist: set.histogram });
    }
  }

  function histogramPoint(index) {
    const value = lines.macdHist[index];
    if (value === null) return { time: toTime(rows[index][0]) };
    return { time: toTime(rows[index][0]), value, color: fade(value >= 0 ? colors.up : colors.down, 0.55) };
  }

  function lineData(name) {
    return name === "macdHist" ? rows.map((_, index) => histogramPoint(index)) : rows.map((_, index) => point(index, lines[name][index]));
  }

  function fill() {
    work();
    series.candles.setData(rows.map((_, index) => bar(index)));
    if (series.volume) series.volume.setData(rows.map((_, index) => volumeBar(index)));
    Object.keys(lines).forEach((name) => series[name] && series[name].setData(lineData(name)));
    if (series.equity) {
      series.equity.applyOptions({ baseValue: { type: "price", price: Number.isFinite(model.equityBase) ? model.equityBase : 0 } });
      if (equityStart) series.equity.removePriceLine(equityStart);
      equityStart = Number.isFinite(model.equityBase)
        ? series.equity.createPriceLine({ price: model.equityBase, color: colors.lineStrong, lineStyle: LineStyle.Dashed, lineWidth: 1, axisLabelVisible: false })
        : null;
      series.equity.setData(rows.map((_, index) => point(index, equityAt(index))));
    }
  }

  // The account's value at a bar's close, where the model gives one (a replay does).
  function equityAt(index) {
    const values = model && model.equity;
    return values && Number.isFinite(values[index]) ? values[index] : null;
  }

  function drawMarks() {
    if (!markers || !model) return;
    const first = rows.length ? rows[0][0] : Infinity;
    const end = rows.length ? rows[rows.length - 1][0] + model.periodMs : -Infinity;
    const inside = model.marks.filter((mark) => mark.ms >= first && mark.ms < end);
    drawn = inside.map((mark) => ({ key: mark.key, kind: mark.kind }));
    inView = inside;
    const list = inside
      .map((mark) => {
        const time = toTime(Math.floor(mark.ms / model.periodMs) * model.periodMs);
        const big = mark.key === selected ? 1.6 : 1;
        if (mark.kind === "long") return { id: mark.key, time, position: "atPriceBottom", price: mark.price, shape: "arrowUp", color: colors.ink, size: big };
        if (mark.kind === "short") return { id: mark.key, time, position: "atPriceTop", price: mark.price, shape: "arrowDown", color: colors.ink, size: big };
        const color = mark.kind === "win" ? colors.gain : mark.kind === "loss" ? colors.loss : mark.kind === "refused" ? colors.ink3 : colors.ink2;
        return { id: mark.key, time, position: "atPriceMiddle", price: mark.price, shape: "circle", color, size: (mark.kind === "refused" ? 0.6 : 0.8) * big };
      })
      .sort((a, b) => a.time - b.time);
    markers.setMarkers(list);
  }

  function drawPosition() {
    priceLines.forEach((line) => series.candles.removePriceLine(line));
    priceLines = [];
    const held = model.position;
    if (!held) return;
    const add = (price, color, title) => priceLines.push(series.candles.createPriceLine({ price, color, title, lineStyle: LineStyle.Dashed, lineWidth: 1, axisLabelVisible: true }));
    add(held.entry, colors.ink2, "Entry");
    if (held.stop !== null) add(held.stop, colors.loss, "Stop-loss");
    if (held.take !== null) add(held.take, colors.gain, "Take-profit");
  }

  // ---- The two lines that name the bar under the pointer, or the newest one.
  function describe(param) {
    if (!rows.length || !model) return;
    const at = param && param.logical !== undefined && param.point ? Math.round(param.logical) : rows.length - 1;
    const index = Math.max(0, Math.min(rows.length - 1, at));
    const [, o, h, l, c, v] = rows[index];
    const tone = c >= o ? "lg-up" : "lg-down";
    const first = node("p", "lg-row");
    if (model.label) first.append(node("span", "lg-name", model.label));
    // On a phone only the close and its change show, one line that keeps clear of the price tags:
    // the open, high, low and the second row are marked.
    [["O", o], ["H", h], ["L", l], ["C", c]].forEach(([name, value]) => {
      const part = name === "C" ? "" : " lg-ohl";
      first.append(node("span", `lg-key${part}`, name), node("span", `${tone}${part}`, formatPrice(value)));
    });
    const before = index > 0 ? rows[index - 1][4] : o;
    const change = ((c - before) / before) * 100;
    first.append(node("span", change < 0 ? "lg-down" : "lg-up", signedPercent(change)));
    const second = node("p", "lg-row lg-more");
    const cell = (name, value, kind) => second.append(node("span", "lg-key", name), node("span", kind || "lg-value", value === null || value === undefined ? "n/a" : value));
    const price = (name) => (lines[name] && lines[name][index] !== null ? formatPrice(lines[name][index]) : null);
    if (shown.has("ema")) {
      cell("EMA 20", price("fast"), "lg-fast");
      cell("EMA 50", price("slow"), "lg-slow");
    }
    if (shown.has("bb")) cell("BB", price("bbUpper") && `${price("bbUpper")} / ${price("bbLower")}`);
    if (shown.has("volume")) cell("Vol", v > 0 ? compact.format(v) : null);
    if (shown.has("rsi")) cell("RSI", lines.rsi[index] === null ? null : lines.rsi[index].toFixed(1));
    if (shown.has("macd")) cell("MACD", lines.macd[index] === null ? null : formatPrice(lines.macd[index]));
    if (series.equity) cell("Account value", equityAt(index) === null ? null : `${equityAt(index).toFixed(2)} USDC`);
    legend.replaceChildren(first, ...(second.childNodes.length ? [second] : []));
    legend.classList.toggle("is-reading", Boolean(param && param.point));
  }

  // ---- The card for one move.
  const REACH = 14; // pixels round a move that count as on it: the markers themselves are small

  // Where a move's marker is drawn: arrows sit under (long) or over (short) their price.
  function centre(mark) {
    if (!chart || !model) return null;
    const x = chart.timeScale().timeToCoordinate(toTime(Math.floor(mark.ms / model.periodMs) * model.periodMs));
    const y = series.candles.priceToCoordinate(mark.price);
    if (x === null || y === null) return null;
    const lift = mark.kind === "long" ? 8 : mark.kind === "short" ? -8 : 0;
    return { x, y: y + lift, price: y };
  }

  // The move under a point: the one the library found, else the nearest within reach.
  function markAt(point, objectId) {
    if (!point || !model) return null;
    if (objectId !== undefined && objectId !== null) {
      const hit = inView.find((item) => item.key === String(objectId));
      if (hit) return hit;
    }
    let best = null;
    let nearest = REACH;
    inView.forEach((mark) => {
      const at = centre(mark);
      if (!at) return;
      const distance = Math.min(Math.hypot(point.x - at.x, point.y - at.y), Math.hypot(point.x - at.x, point.y - at.price));
      if (distance <= nearest) {
        nearest = distance;
        best = mark;
      }
    });
    return best;
  }

  function hover(param) {
    if (pinned || pointer !== "mouse") return; // a finger opens the card by tapping
    const mark = param && param.point ? markAt(param.point, param.hoveredObjectId) : null;
    holder.classList.toggle("is-pointing", Boolean(mark));
    if (mark) showTip(mark);
    else hideTip();
  }

  function fillTip(info) {
    const head = node("p", "tip-head");
    const seal = info.seal ? sealMark(info.seal.hash, { locked: Boolean(info.seal.sealed) }) : null;
    if (seal) head.append(seal);
    head.append(node("span", `tip-title${info.tone ? ` ${info.tone}` : ""}`, info.title));
    if (info.when) head.append(node("span", "tip-when", info.when));
    const parts = [head];
    if (info.rows && info.rows.length) {
      const facts = node("dl", "tip-rows");
      // Each fact in its own group, so on a narrow chart they flow as pairs and never split.
      info.rows.forEach(([label, value, tone]) => {
        const pair = node("div");
        pair.append(node("dt", "", label), node("dd", tone || "", value));
        facts.append(pair);
      });
      parts.push(facts);
    }
    if (info.why) parts.push(node("p", "tip-why", info.why));
    if (info.more) parts.push(node("p", "tip-hint", pointer === "mouse" ? "Click to read the full reason" : "Tap again to read the full reason"));
    tip.replaceChildren(...parts);
  }

  function showTip(mark) {
    if (!mark.tip) {
      hideTip();
      return;
    }
    if (hovered !== mark.key || tip.hidden) {
      fillTip(mark.tip);
      tip.hidden = false;
      hovered = mark.key;
      overlay.request();
    }
    placeTip();
  }

  function hideTip() {
    if (tip.hidden && hovered === null) return;
    tip.hidden = true;
    hovered = null;
    pinned = false;
    holder.classList.remove("is-pointing");
    overlay.request();
  }

  // Beside the move, on whichever side has room, never over the price axis or off the chart. On a
  // narrow chart (a phone) there is no side with room: the card spans the plot, at the top or the
  // bottom, whichever is further from the move.
  function placeTip() {
    if (tip.hidden || hovered === null || !chart) return;
    const mark = inView.find((item) => item.key === hovered);
    const at = mark ? centre(mark) : null;
    const plot = chart.timeScale().width();
    if (!at || at.x < 0 || at.x > plot) {
      hideTip();
      return;
    }
    const gap = 16;
    const edge = 8;
    const docked = plot < DOCK_BELOW;
    tip.classList.toggle("is-docked", docked);
    tip.style.width = docked ? `${Math.round(plot - 2 * edge)}px` : "";
    if (docked) {
      const pane = chart.panes()[0].getHeight();
      const height = tip.offsetHeight;
      const top = at.y > pane / 2 ? edge : Math.max(edge, pane - height - edge);
      tip.style.transform = `translate(${edge}px, ${Math.round(top)}px)`;
      return;
    }
    const width = tip.offsetWidth;
    const height = tip.offsetHeight;
    let left = at.x + gap;
    if (left + width > plot - edge) left = at.x - gap - width;
    left = Math.max(edge, Math.min(left, plot - width - edge));
    const top = Math.max(edge, Math.min(at.y - height / 2, holder.clientHeight - height - edge));
    tip.style.transform = `translate(${Math.round(left)}px, ${Math.round(top)}px)`;
  }

  // A move that is gone (another picture) takes its card with it; one still there keeps it in place.
  function refreshTip() {
    if (hovered === null) return;
    const mark = inView.find((item) => item.key === hovered);
    if (!mark || !mark.tip) {
      hideTip();
      return;
    }
    fillTip(mark.tip);
    requestAnimationFrame(placeTip);
  }

  function showRange(saved) {
    const width = Math.max(1, (holder.clientWidth || 600) - 60);
    const bars = Math.max(24, Math.min(rows.length, Math.round(width / BAR_PIXELS)));
    chart.timeScale().setVisibleLogicalRange(saved || { from: rows.length - bars, to: rows.length - 1 + RIGHT_BARS });
  }

  function summarise() {
    const last = rows[rows.length - 1];
    holder.setAttribute("aria-label", `Price chart, ${model.label || ""} candles. Last ${formatPrice(model.last ?? last[4])}. ${model.marks.length} agent moves; select one in the decisions list to read why.`);
  }

  const controls = {
    // A whole new picture: another length or source, other moves, another position.
    setModel(next) {
      const fresh = !model || next.key !== model.key || next.periodMs !== model.periodMs;
      const saved = ranges.get(next.key); // read before new data moves the view and is saved under this key
      model = { ...next };
      selected = next.selected ?? selected;
      rows = next.candles;
      if (!chart) {
        build();
      } else if (fresh) {
        chart.applyOptions({ timeScale: { timeVisible: model.periodMs < DAY } });
      }
      if (!rows.length) return;
      fill();
      drawMarks();
      drawPosition();
      if (fresh) showRange(saved);
      requestAnimationFrame(() => {
        sizePanes();
        requestAnimationFrame(tidyLabels); // once the chart has drawn with its new scale
      });
      describe(null);
      summarise();
      refreshTip();
      overlay.request();
    },
    // The newest bar moved, or the next one opened. Anything else goes through `setModel`.
    update({ candles: next, last, equity: values }) {
      if (!chart || !model || !next.length || !rows.length || next[0][0] !== rows[0][0]) return false;
      const added = next.length - rows.length;
      if (added < 0 || added > MAX_ADDED) return false;
      const before = rows.length;
      rows = next;
      model.candles = next;
      model.last = last;
      if (values) model.equity = values;
      work();
      // The bar that was newest is written once more as it closed, then each new one is added.
      for (let index = Math.max(0, before - 1); index < rows.length; index += 1) {
        series.candles.update(bar(index));
        if (series.volume) series.volume.update(volumeBar(index));
        Object.keys(lines).forEach((name) => series[name] && series[name].update(name === "macdHist" ? histogramPoint(index) : point(index, lines[name][index])));
        if (series.equity) series.equity.update(point(index, equityAt(index)));
      }
      describe(null);
      summarise();
      requestAnimationFrame(() => {
        if (hovered !== null) placeTip();
        requestAnimationFrame(tidyLabels); // once the chart has drawn with its new scale
      });
      return true;
    },
    select(key) {
      selected = key;
      drawMarks();
      overlay.request();
      // A move out of view is brought into it.
      const mark = key === null || !model ? null : model.marks.find((item) => item.key === key);
      if (!mark || !chart) return;
      const index = barAt(rows, mark.ms);
      const range = chart.timeScale().getVisibleLogicalRange();
      if (index < 0 || !range || (index >= range.from && index <= range.to)) return;
      const span = range.to - range.from;
      chart.timeScale().setVisibleLogicalRange({ from: index - span / 2, to: index + span / 2 });
    },
    zoom(factor) {
      if (!chart) return;
      const range = chart.timeScale().getVisibleLogicalRange();
      if (!range) return;
      const span = Math.max(12, Math.min(rows.length + RIGHT_BARS, (range.to - range.from) * factor));
      chart.timeScale().setVisibleLogicalRange({ from: range.to - span, to: range.to });
    },
    latest() {
      if (chart) chart.timeScale().scrollToRealTime();
    },
    reset() {
      if (!chart || !model) return;
      ranges.delete(model.key);
      showRange(null);
    },
    setIndicators(list) {
      shown = new Set(list);
      if (!model) return;
      const keep = chart ? chart.timeScale().getVisibleLogicalRange() : null;
      chart.remove();
      chart = null;
      build();
      fill();
      drawMarks();
      drawPosition();
      if (keep) chart.timeScale().setVisibleLogicalRange(keep);
      requestAnimationFrame(() => {
        sizePanes();
        requestAnimationFrame(tidyLabels); // once the chart has drawn with its new scale
      });
      describe(null);
    },
    // Where a move is drawn, in the holder's pixels: what a pointer would click.
    markPoint(key) {
      const mark = model && model.marks.find((item) => item.key === key);
      if (!mark || !chart) return null;
      const x = chart.timeScale().timeToCoordinate(toTime(Math.floor(mark.ms / model.periodMs) * model.periodMs));
      const y = series.candles.priceToCoordinate(mark.price);
      return x === null || y === null ? null : { x, y };
    },
    newest() {
      return rows.length ? rows[rows.length - 1].slice() : null;
    },
    // What is drawn, in words a test can check: the canvas itself says nothing.
    summary() {
      const range = chart ? chart.timeScale().getVisibleLogicalRange() : null;
      const from = range ? Math.max(0, Math.ceil(range.from)) : 0;
      const to = range ? Math.min(rows.length - 1, Math.floor(range.to)) : -1;
      const quiet = rows.filter(([, o, h, l, c, v]) => v === 0 && o === h && h === l && l === c).length;
      return {
        label: model ? model.label : "",
        bars: rows.length,
        visible: Math.max(0, to - from + 1),
        quiet,
        series: Object.keys(series),
        indicators: [...shown],
        marks: drawn.slice(),
        selected,
        lines: priceLines.map((line) => line.options().title),
        unlabelled: unlabelled.map((line) => line.title),
        offscreen: offscreenLevels(),
        last: model ? model.last : null,
        newest: rows.length ? rows[rows.length - 1].slice() : null,
        equity: series.equity && series.equity.data().length ? series.equity.data().at(-1).value ?? null : null, // the value the pane draws last
      };
    },
    // The card showing now, in words a test can check, or null.
    tip() {
      return tip.hidden ? null : { key: hovered, text: tip.textContent };
    },
    destroy() {
      themeWatch.disconnect();
      if (chart) chart.remove();
      chart = null;
    },
  };

  // The theme toggle repaints the chart in the page's other colours.
  const themeWatch = new MutationObserver(() => {
    colors = palette(root);
    if (!chart || !model) return;
    controls.setIndicators([...shown]);
  });
  themeWatch.observe(root, { attributes: true, attributeFilter: ["data-theme"] });
  holder.addEventListener("dblclick", () => controls.reset());
  holder.addEventListener("pointerdown", (event) => {
    pointer = event.pointerType === "mouse" ? "mouse" : "touch";
  }, true);
  holder.addEventListener("pointermove", (event) => {
    if (event.pointerType === "mouse") pointer = "mouse";
  });
  holder.addEventListener("pointerleave", (event) => {
    if (event.pointerType === "mouse" && !pinned) hideTip();
  });
  holder.chartApi = controls; // read by the browser tests: where a move is, and the newest bar
  return controls;
}
