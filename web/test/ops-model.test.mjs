// The operations page's arithmetic: how near a cap reads, the wording of times and amounts, the
// agents' hours, and the status strip from whatever panels have arrived.
import assert from "node:assert/strict";
import { test } from "node:test";
import * as m from "../src/ops/model.js";

test("a cap reads amber from 80 % and red at it, as the server says", () => {
  assert.equal(m.level(0, 100), "ok");
  assert.equal(m.level(79, 100), "ok");
  assert.equal(m.level(80, 100), "amber");
  assert.equal(m.level(100, 100), "red");
  assert.equal(m.level(250, 100), "red");
  assert.equal(m.level(5, 0), "ok"); // no cap
  assert.equal(m.share(150, 100), 100);
  assert.equal(m.share(-1, 100), 0);
});

test("ages read against their own thresholds", () => {
  assert.equal(m.ageLevel(30_000, 60_000, 120_000), "ok");
  assert.equal(m.ageLevel(60_000, 60_000, 120_000), "amber");
  assert.equal(m.ageLevel(120_000, 60_000, 120_000), "red");
});

test("amounts and times read plainly", () => {
  assert.equal(m.usd(1234.5), "1,234.50");
  assert.equal(m.usd(-30), "−30.00");
  assert.equal(m.usd(-0.001), "0.00");
  assert.equal(m.signedUsd(50), "+50.00");
  assert.equal(m.signedUsd(null), "–");
  assert.equal(m.inj(0.0712), "0.0712 INJ");
  assert.equal(m.tokens(5_000_000), "5.0M");
  assert.equal(m.tokens(189_000), "189k");
  assert.equal(m.bytes(1_250_000), "1.3 MB");
  assert.equal(m.duration(1700), "1.7 s");
  assert.equal(m.duration(42_000), "42 s");
  assert.equal(m.duration(125 * 60_000), "2 h 5 min");
  assert.equal(m.duration(3 * m.DAY + 5), "3 d");
  assert.equal(m.ago(1000, 1000 + 3 * m.MINUTE), "3 min ago");
  assert.equal(m.ago(1000 + m.MINUTE, 1000), "in 1 min");
  assert.equal(m.ago(null, 1), "never");
  const t = Date.UTC(2026, 11, 4, 14, 25, 7);
  assert.equal(m.utc(t), "12-04 14:25");
  assert.equal(m.clock(t), "14:25:07 UTC");
  assert.equal(m.hourOf(t), "14:00");
  assert.equal(m.short("0x1234567890abcdef1234567890abcdef12345678"), "0x1234…5678");
});

test("an hour's decisions stack as decided, skipped and failed", () => {
  const stacks = m.hourStacks([{ hour_ms: 0, hold: 3, entered: 1, skipped: 5, no_decision: 1, rejected: 1 }, { hour_ms: m.HOUR }]);
  assert.deepEqual(stacks[0], { hour_ms: 0, decided: 4, skipped: 5, failed: 2, total: 11 });
  assert.deepEqual(stacks[1], { hour_ms: m.HOUR, decided: 0, skipped: 0, failed: 0, total: 0 });
  assert.deepEqual(m.sumStacks(stacks), { decided: 4, skipped: 5, failed: 2, total: 11 });
  assert.equal(m.codeTone("skipped", "NO_CHANGE"), "ok");
  assert.equal(m.codeTone("skipped", "GRANT_MISSING"), "amber");
  assert.equal(m.codeTone("no_decision", "CYCLE_TIMEOUT"), "red");
  assert.equal(m.dayTokens({ lanes: { decision: { tokens: 10 }, chat: { tokens: 5 } } }), 15);
});

test("the status strip shows what has arrived and colours what needs a look", () => {
  assert.deepEqual(m.strip({}), []);
  const tiles = m.strip({
    agents: { kill_switch: true, open_txs: [{ age_ms: 130_000 }], signer: { held: true, waiting: 2, entries_waiting: 1, max_waiting_entries: 3 } },
    alerts: { heartbeat: { age_ms: 4000, level: "ok" }, critical_24h: 1, last_24h: [{ n: 1 }], unsent: 1, backup: { configured: true, last: { age_ms: 4 * m.HOUR, level: "red" } } },
    users: { slots: { used: 190, cap: 200, level: "amber" }, total: 230 },
    key: { grantee: { inj: 0.07, min_inj: 0.05, level: "amber" } },
    money: { totals: { positions: 3, notional_usd: 1200 } },
  });
  const by = Object.fromEntries(tiles.map((t) => [t.label, t]));
  assert.equal(by["Kill switch"].level, "red");
  assert.equal(by.Signer.level, "red"); // open past tx_unknown's two minutes
  assert.equal(by.Signer.value, "1 open, oldest 2 min");
  assert.equal(by["Alerts 24 h"].value, "1 critical");
  assert.equal(by["Alerts 24 h"].hint, "1 not delivered");
  assert.equal(by.Backup.level, "red");
  assert.equal(by.Wallets.value, "190 of 200 slots");
  assert.equal(by["Server key"].level, "amber");
  assert.equal(by["Open positions"].hint, "1,200.00 USD notional");
});
