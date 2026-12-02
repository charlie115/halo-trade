// The chart's newest bar, pushed by our own server over a WebSocket. Market data only: nothing
// sent names a wallet, and nothing received is trusted past its shape.

const RETRY_FIRST_MS = 1000;
const RETRY_MOST_MS = 30_000;
const BUSY_RETRY_MS = 30_000; // the server said it has too many sockets open: ask again later
const POLICY = 1008; // the server refused what was asked: asking again the same way will not help
const BUSY = 1013;

function socketUrl() {
  const scheme = window.location.protocol === "https:" ? "wss:" : "ws:";
  return `${scheme}//${window.location.host}/onboard/live`;
}

// [open ms, open, high, low, close] and the volume when there is one, every value a finite number.
export function barRow(bar) {
  if (!Array.isArray(bar) || (bar.length !== 5 && bar.length !== 6)) return null;
  const row = bar.map(Number);
  if (!row.every(Number.isFinite) || row.slice(1, 5).some((value) => value <= 0) || (row.length === 6 && row[5] < 0)) return null;
  const [, open, high, low, close] = row;
  if (high < Math.max(open, close) || low > Math.min(open, close)) return null;
  return row;
}

// Puts a live bar into rows the server sent earlier: the same bar is replaced, a newer one is added.
// Returns the rows to draw, or null when the bar is older than what is there (nothing to do).
export function mergeBar(rows, bar, periodMs) {
  if (!rows.length) return null;
  const last = rows[rows.length - 1];
  if (bar[0] === last[0]) return [...rows.slice(0, -1), bar];
  if (bar[0] < last[0] || (bar[0] - last[0]) % periodMs !== 0) return null;
  return [...rows, bar];
}

// One socket, one watch at a time. `onBar(source, interval, row)` and `onState("live" | "down" | "off")`.
export function openLive({ onBar, onState, Socket = window.WebSocket }) {
  let socket = null;
  let want = null;
  let retryMs = RETRY_FIRST_MS;
  let timer = null;
  let stopped = true;
  let state = "off";

  function say(next) {
    if (next === state) return;
    state = next;
    onState(next);
  }

  function send() {
    if (socket && socket.readyState === 1 && want) socket.send(JSON.stringify({ watch: want }));
  }

  function later(ms) {
    clearTimeout(timer);
    timer = setTimeout(connect, ms + Math.random() * 400);
  }

  function connect() {
    clearTimeout(timer);
    if (stopped || !want || socket) return;
    let opened;
    try {
      opened = new Socket(socketUrl());
    } catch {
      say("down");
      later(retryMs);
      return;
    }
    socket = opened;
    opened.onopen = () => {
      retryMs = RETRY_FIRST_MS;
      send();
    };
    opened.onmessage = (event) => {
      if (opened !== socket || typeof event.data !== "string" || event.data.length > 4096) return;
      let message;
      try {
        message = JSON.parse(event.data);
      } catch {
        return;
      }
      if (!message || !want || message.source !== want.source || message.interval !== want.interval) return;
      if (message.type === "state") say(message.upstream === "live" ? "live" : "down");
      if (message.type === "bar") {
        const row = barRow(message.bar);
        if (row) onBar(message.source, message.interval, row);
      }
    };
    opened.onclose = (event) => {
      if (opened !== socket) return;
      socket = null;
      if (stopped) return;
      if (event.code === POLICY) {
        stopped = true;
        say("off");
        return;
      }
      say("down");
      later(event.code === BUSY ? BUSY_RETRY_MS : retryMs);
      retryMs = Math.min(RETRY_MOST_MS, retryMs * 2);
    };
  }

  return {
    // What the chart shows now. A new watch replaces the old one on the same socket.
    watch(source, interval) {
      const changed = !want || want.source !== source || want.interval !== interval;
      if (!changed && !stopped) return; // already watching, or already trying again
      want = { source, interval };
      stopped = false;
      if (changed && state === "live") say("down"); // until the server says this one is live
      if (socket) send();
      else connect();
    },
    // A hidden tab or a page with no chart: no socket.
    stop() {
      stopped = true;
      clearTimeout(timer);
      const open = socket;
      socket = null;
      if (open) open.close(1000);
      say("off");
    },
    get state() {
      return state;
    },
  };
}
