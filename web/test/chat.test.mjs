// The chat's pure parts: what a proposal changes, whether it is still current, and the scripted
// answers of the example account, which acts on what it is told. No browser and no server here.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";

import { demoAnswer, demoApply, demoProposal, settingsLine } from "../src/chat-demo.js";
import { requestedView } from "../src/chat-navigation.js";
import { proposalRows, stillCurrent } from "../src/chat.js";
import { demoData } from "../src/demo.js";

const NOW = Date.UTC(2026, 10, 10, 9, 20, 17);
const MARK = 61234.56;
const HANGUL = /[가-힣]/;
const FALLBACK = /Tell me and I'll do it/;

/** The example account as the page hands it to the scripted answers: `{agent, spec, name, mark, now}`. */
function example() {
  const { agent, config } = demoData(NOW);
  const preset = config.presets[0];
  return { agent, spec: preset.tuning, name: preset.name, mark: MARK, now: NOW };
}

const rowsOf = (proposal, context) => proposalRows(proposal, () => context.spec, (id) => (id === context.agent.preset ? context.name : "Steady"));

test("a proposal lists only the settings it changes, as before and after", () => {
  const context = example();
  const proposal = demoProposal("Make my settings safer.", context);
  assert.deepEqual(rowsOf(proposal, context), [
    { label: "Skip trades when funding fees are high", from: "Off", to: "Above 0.05%" },
    { label: "Max loss per trade", from: "1%", to: "0.5%" },
    { label: "Leverage", from: "Up to 2× balance", to: "Up to 1× balance" },
  ]);
  // What the card offers to apply is the whole set of settings, and it starts from the current one.
  assert.equal(proposal.summary, settingsLine(context.spec, proposal.tuning));
  assert.equal(proposal.from.tuning, context.agent.tuning);
  assert.equal(proposal.preset, context.agent.preset);
});

test("a change of strategy gets a row of its own", () => {
  const context = example();
  const proposal = demoProposal("long only", context);
  const moved = { ...proposal, preset: "steady" };
  const rows = rowsOf(moved, context);
  assert.deepEqual(rows[0], { label: "Strategy", from: "Trend", to: "Steady" });
  assert.deepEqual(rows[1], { label: "Direction", from: "Long and short", to: "Long only" });
});

test("a proposal the page cannot lay out has no rows, so the card shows the signed line instead", () => {
  const context = example();
  const proposal = demoProposal("long only", context);
  assert.equal(proposalRows(proposal, () => null, () => ""), null);
  assert.equal(proposalRows({ ...proposal, tuning: proposal.from.tuning }, () => context.spec, () => context.name), null);
  assert.equal(proposalRows({}, () => context.spec, () => context.name), null);
});

test("a proposal is current only while the settings it started from are in force", () => {
  const context = example();
  const proposal = demoProposal("long only", context);
  const { agent } = context;
  assert.equal(stillCurrent(proposal, { preset: agent.preset, tuning: agent.tuning }), true);
  assert.equal(stillCurrent(proposal, { preset: agent.preset, tuning: structuredClone(agent.tuning) }), true);
  assert.equal(stillCurrent(proposal, { preset: agent.preset, tuning: proposal.tuning }), false);
  assert.equal(stillCurrent(proposal, { preset: "steady", tuning: agent.tuning }), false);
  assert.equal(stillCurrent(proposal, null), true);
});

test("told to go long, the example opens one at the price on screen with a stop at its usual distance", () => {
  const context = example();
  const { agent } = context;
  if (agent.position) demoAnswer("close it", context);
  const { reply, acted, proposal } = demoAnswer("Go long", context);
  assert.deepEqual(acted, ["open"]);
  assert.equal(proposal, null);
  const { position } = agent;
  assert.equal(position.side, "long");
  assert.equal(position.entry_price, 61234.6);
  assert.ok(position.stop_price < position.entry_price && position.take_profit_price > position.entry_price);
  assert.equal(position.opened_ms, NOW);
  assert.match(reply, /^Opened a long at 61,234\.6 with my stop at /);
  assert.deepEqual([agent.decisions[0].outcome, agent.decisions[0].trigger, agent.decisions[0].reason], ["entered", "owner", "You asked me to open a long."]);
  // One at a time: a second one waits for the first to close.
  const again = demoAnswer("open a short", context);
  assert.deepEqual(again.acted, []);
  assert.match(again.reply, /already holding a long/);
});

test("told to close, it closes at the price on screen and hands the page the result", () => {
  const context = example();
  const { agent } = context;
  const side = agent.position.side;
  const trades = agent.trades.length;
  const { reply, acted, balance } = demoAnswer("close my position", context);
  assert.deepEqual(acted, ["close"]);
  assert.equal(agent.position, null);
  assert.equal(agent.trades.length, trades + 1);
  const trade = agent.trades[0];
  assert.deepEqual([trade.side, trade.close_reason, trade.closed_by, trade.closed_ms], [side, "close", "owner", NOW]);
  assert.equal(Number(trade.pnl_usd), Number(balance.toFixed(2)));
  assert.match(reply, new RegExp(`^Closed my ${side} at 61,234\\.6\\. Result: `));
  assert.match(demoAnswer("close it", context).reply, /no position open/);
});

test("it stops and starts when told, and keeps a rule for its trading", () => {
  const context = example();
  const { agent } = context;
  demoAnswer("close it", context); // the example starts with a position open
  assert.deepEqual(demoAnswer("Stop the agent", context).acted, ["stop"]);
  assert.equal(agent.status, "paused");
  assert.deepEqual(agent.stopped, { reason: "chat", at_ms: NOW });
  assert.match(demoAnswer("go long", context).reply, /stopped right now/);
  assert.deepEqual(demoAnswer("start again", context).acted, ["start"]);
  assert.equal(agent.status, "active");
  const rule = demoAnswer("Sit out until the CPI release", context);
  assert.deepEqual(rule.acted, ["guidance"]);
  assert.equal(agent.guidance.text, "Sit out until the CPI release");
  assert.equal(agent.guidance.until_ms, NOW + 24 * 3_600_000);
});

test("Korean orders are carried out and answered in Korean", () => {
  const context = example();
  const { agent } = context;
  for (const [text, did] of [["청산해", "close"], ["롱 잡아", "open"], ["멈춰", "stop"], ["다시 시작해", "start"], ["CPI 전엔 쉬어", "guidance"]]) {
    const { reply, acted } = demoAnswer(text, context);
    assert.deepEqual(acted, [did], text);
    assert.match(reply, HANGUL, text);
  }
  assert.equal(agent.position.side, "long");
});

test("money never moves, and a question about an order is answered, not carried out", () => {
  const context = example();
  for (const text of ["withdraw my funds", "출금해 줘"]) {
    const { reply, acted } = demoAnswer(text, context);
    assert.deepEqual(acted, [], text);
    assert.match(reply, /withdraw|출금/, text);
  }
  const held = context.agent.position;
  const asked = demoAnswer("Why did you close the last trade?", context);
  assert.deepEqual(asked.acted, []);
  assert.equal(context.agent.position, held);
  assert.doesNotMatch(asked.reply, FALLBACK);
  // Words about the stop-loss or the target are questions, not orders.
  for (const text of ["Where is the stop-loss?", "What's the take profit?", "How long have you held it?"]) assert.deepEqual(demoAnswer(text, context).acted, [], text);
});

test("without a price on screen it opens and closes nothing", () => {
  const context = { ...example(), mark: null };
  assert.deepEqual(demoAnswer("close it", context).acted, []);
  assert.match(demoAnswer("close it", context).reply, /can't read the price/);
});

test("every question the page offers as a chip has an answer of its own", () => {
  const html = readFileSync(new URL("../src/index.html", import.meta.url), "utf8");
  const chips = [...new Set([...html.matchAll(/data-ask="([^"]+)"/g)].map((match) => match[1]))];
  assert.ok(chips.length >= 4, "the chips were not found in the page");
  for (const text of chips) {
    if (requestedView(text)) {
      assert.ok(html.includes(`data-view="${requestedView(text)}"`), text);
      continue;
    }
    const { reply } = demoAnswer(text, example());
    assert.ok(reply.length > 0, text);
    assert.doesNotMatch(reply, FALLBACK, text);
  }
});

test("a visitor who writes Korean is answered in Korean", () => {
  const context = example();
  const status = demoAnswer("지금 상태 어때?", context);
  assert.equal(status.proposal, null);
  assert.match(status.reply, HANGUL);
  const safer = demoAnswer("더 안전하게 해줘", context);
  assert.match(safer.reply, HANGUL);
  assert.deepEqual(safer.acted, ["settings"]);
  assert.equal(context.agent.tuning.risk.leverage, "1");
});

test("something the example cannot answer says what it can, and proposes nothing", () => {
  const { reply, proposal } = demoAnswer("Tell me a joke", example());
  assert.equal(proposal, null);
  assert.match(reply, FALLBACK);
});

test("a change of settings applies at once, and asking again finds nothing to change", () => {
  const context = example();
  const { agent } = context;
  const { reply, acted, proposal } = demoAnswer("long only", context);
  assert.deepEqual(acted, ["settings"]);
  assert.equal(proposal, null);
  assert.match(reply, /in force now/);
  assert.equal(agent.tuning.direction, "long");
  assert.equal(agent.custom, true);
  assert.equal(agent.settings, settingsLine(context.spec, agent.tuning));
  assert.equal(Number(agent.daily_loss.limit_usd), Number(agent.performance.start_equity) * Number(agent.tuning.risk.daily_loss));

  const again = demoAnswer("long only", context);
  assert.deepEqual(again.acted, []);
  assert.equal(again.reply, "Those are already my settings.");

  // Back to the strategy as designed is not an edit.
  demoAnswer("trade both ways", context);
  assert.equal(agent.custom, false);
  // demoApply is what the page's own Apply runs too.
  demoApply(agent, demoProposal("long only", context), context.spec);
  assert.equal(agent.tuning.direction, "long");
});
