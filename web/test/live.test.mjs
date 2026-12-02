// The live bar socket: what a pushed bar may look like, how it joins the candles already read, and
// how the socket comes back after a drop. A fake WebSocket stands in for the server.
import assert from "node:assert/strict";
import { test } from "node:test";
import { barRow, mergeBar, openLive } from "../src/live.js";

const HOUR = 3_600_000;

globalThis.window = { location: { protocol: "https:", host: "trade.example" } };

test("a bar is five or six finite numbers that make a candle", () => {
  assert.deepEqual(barRow([HOUR, "100", "102", "99", "101", "3.5"]), [HOUR, 100, 102, 99, 101, 3.5]);
  assert.deepEqual(barRow([HOUR, "100", "102", "99", "101"]), [HOUR, 100, 102, 99, 101]);
  for (const bad of [
    null,
    "bar",
    [HOUR, "100", "102", "99"], // too short
    [HOUR, "100", "102", "99", "101", "1", "2"], // too long
    [HOUR, "100", "102", "99", "x"], // not a number
    [HOUR, "100", "102", "99", "0"], // a price of zero
    [HOUR, "100", "100.5", "99", "101"], // high under the close
    [HOUR, "100", "102", "100.5", "101"], // low over the open
    [HOUR, "100", "102", "99", "101", "-1"], // negative volume
  ]) {
    assert.equal(barRow(bad), null, JSON.stringify(bad));
  }
});

test("a live bar replaces the same bar, adds the next one and never goes back", () => {
  const rows = [[0, 1, 2, 1, 2, 5], [HOUR, 2, 3, 2, 3, 6]];
  assert.deepEqual(mergeBar(rows, [HOUR, 2, 4, 2, 4, 9], HOUR), [[0, 1, 2, 1, 2, 5], [HOUR, 2, 4, 2, 4, 9]]);
  assert.deepEqual(mergeBar(rows, [2 * HOUR, 4, 4, 4, 4, 1], HOUR).length, 3);
  assert.equal(mergeBar(rows, [0, 1, 9, 1, 9, 9], HOUR), null); // older than the newest
  assert.equal(mergeBar(rows, [HOUR + 60_000, 1, 1, 1, 1, 1], HOUR), null); // not on a bar boundary
  assert.equal(mergeBar([], [HOUR, 1, 1, 1, 1], HOUR), null);
  assert.deepEqual(rows[1], [HOUR, 2, 3, 2, 3, 6]); // the rows read before are left as they were
});

class FakeSocket {
  static made = [];
  constructor(url) {
    this.url = url;
    this.readyState = 0;
    this.sent = [];
    FakeSocket.made.push(this);
  }
  send(text) {
    this.sent.push(JSON.parse(text));
  }
  close() {
    this.readyState = 3;
  }
  open() {
    this.readyState = 1;
    this.onopen();
  }
  push(message) {
    this.onmessage({ data: JSON.stringify(message) });
  }
  drop(code) {
    this.readyState = 3;
    this.onclose({ code });
  }
}

function harness(t) {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  FakeSocket.made = [];
  const bars = [];
  const states = [];
  const live = openLive({ onBar: (...args) => bars.push(args), onState: (state) => states.push(state), Socket: FakeSocket });
  return { live, bars, states };
}

test("one watch is sent on open, a bar for it is passed on, and others are ignored", (t) => {
  const { live, bars, states } = harness(t);
  live.watch("", "1h");
  live.watch("", "1h"); // the same watch again opens nothing more
  assert.equal(FakeSocket.made.length, 1);
  const socket = FakeSocket.made[0];
  assert.equal(socket.url, "wss://trade.example/onboard/live");
  socket.open();
  assert.deepEqual(socket.sent, [{ watch: { source: "", interval: "1h" } }]);
  socket.push({ type: "state", source: "", interval: "1h", upstream: "live" });
  socket.push({ type: "bar", source: "", interval: "1h", period_ms: HOUR, bar: [HOUR, "1", "2", "1", "2"] });
  socket.push({ type: "bar", source: "", interval: "4h", period_ms: 4 * HOUR, bar: [0, "1", "2", "1", "2"] }); // not what is watched
  socket.push({ type: "bar", source: "", interval: "1h", period_ms: HOUR, bar: [HOUR, "1", "0.5", "1", "2"] }); // not a candle
  socket.onmessage({ data: "not json" });
  assert.deepEqual(bars, [["", "1h", [HOUR, 1, 2, 1, 2]]]);
  assert.deepEqual(states, ["live"]);

  live.watch("injective", "15m"); // another watch on the same socket
  assert.equal(FakeSocket.made.length, 1);
  assert.deepEqual(socket.sent[1], { watch: { source: "injective", interval: "15m" } });
  assert.deepEqual(states, ["live", "down"]); // until the server says this one is live
});

test("a dropped socket comes back after a wait that grows, and a refusal stops it", (t) => {
  const { live, states } = harness(t);
  live.watch("", "1h");
  FakeSocket.made[0].open();
  FakeSocket.made[0].drop(1006);
  assert.deepEqual(states, ["down"]);
  t.mock.timers.tick(1500);
  assert.equal(FakeSocket.made.length, 2);
  FakeSocket.made[1].drop(1006); // never opened: the wait doubles
  t.mock.timers.tick(1500);
  assert.equal(FakeSocket.made.length, 2);
  t.mock.timers.tick(1000);
  assert.equal(FakeSocket.made.length, 3);
  FakeSocket.made[2].open();
  assert.deepEqual(FakeSocket.made[2].sent, [{ watch: { source: "", interval: "1h" } }]);

  FakeSocket.made[2].drop(1008); // the server refused the watch: asking again will not help
  t.mock.timers.tick(60_000);
  assert.equal(FakeSocket.made.length, 3);
  assert.equal(states[states.length - 1], "off");
});

test("a busy server is asked again only after half a minute, and stop closes the socket", (t) => {
  const { live, states } = harness(t);
  live.watch("", "1h");
  FakeSocket.made[0].drop(1013);
  t.mock.timers.tick(20_000);
  assert.equal(FakeSocket.made.length, 1);
  t.mock.timers.tick(11_000);
  assert.equal(FakeSocket.made.length, 2);
  FakeSocket.made[1].open();
  live.stop();
  assert.equal(FakeSocket.made[1].readyState, 3);
  assert.equal(states[states.length - 1], "off");
  t.mock.timers.tick(60_000);
  assert.equal(FakeSocket.made.length, 2); // stopped: no new socket
  live.watch("", "1h"); // a page with the price again
  assert.equal(FakeSocket.made.length, 3);
});
