// "How each check works": the steps one check of the market goes through, in order, with who keeps
// each one. Injective checks what the wallet signed, our server runs code the AI cannot change, and
// the AI only picks among what the rules allow. Built from the same settings the page shows and the
// wallet signs, so the numbers here are the ones in force. No DOM here.
//
// Keep it true to the server: the order its decision loop runs in (read, rules, AI, limits, order),
// the exits in `strategies.py`, the checks in `limits.py` and the grant in `grants.py`.

import { everyLabel } from "./tune.js";

export const WHO = { server: "Our server", ai: "AI", chain: "Injective" };

const percent = (fraction) => `${Number((Number(fraction) * 100).toFixed(2))}%`;
const isNumber = (value) => value !== null && value !== undefined && value !== "" && Number.isFinite(Number(value));
const list = (value) => (Array.isArray(value) ? value : []);

const DIRECTIONS = {
  both: "Long or short, whichever way the rules point.",
  long: "Long trades only.",
  short: "Short trades only.",
};

// One sentence per filter that is on, in the words the settings rows use.
function checkLines(checks) {
  const on = (name) => checks && checks[name] && checks[name].on !== false;
  const lines = [];
  if (checks && checks.stretched && isNumber(checks.stretched.multiple)) lines.push(`Only after a 24-hour move of at least ${checks.stretched.multiple}× the hourly move.`);
  if (checks && checks.volatility && isNumber(checks.volatility.above)) lines.push(`Only when volatility is above ${checks.volatility.above}× normal.`);
  if (on("higher_timeframe") && checks.higher_timeframe) lines.push("Not against the 4-hour trend.");
  if (on("fomc") && checks.fomc && isNumber(checks.fomc.hours)) lines.push(`Not within ${checks.fomc.hours} hours of a Fed decision.`);
  if (on("funding") && checks.funding && isNumber(checks.funding.bps)) lines.push(`Not when funding fees are above ${Number((Number(checks.funding.bps) / 100).toPrecision(2))}%.`);
  return lines;
}

/** The take-profit one menu step above the chosen one, or null. */
function furtherTarget(tuning, options) {
  const further = list(options && options.take_profit_atr).filter((step) => step > tuning.take_profit_atr);
  return further.length ? Math.min(...further) : null;
}

/**
 * The steps, each `{ who, title, lines }`, `who` a key of WHO.
 *
 * - `ticker`: the market, "BTC/USDC PERP".
 * - `preset`: `{ name, summary }` of the chosen strategy, or null before one is chosen.
 * - `tuning`: the settings it runs with, or null (the server's plan stands in).
 * - `options`: the menus for this preset, for the longer target. Optional.
 * - `plan`: the server's `/onboard/config` plan (interval, risk and drawdown defaults).
 * - `balance`: the account in USDC, or null when it has not been read.
 */
export function flowSteps({ ticker, preset = null, tuning = null, options = null, plan = {}, balance = null }) {
  const market = ticker || "the market";
  const every = tuning && isNumber(tuning.interval_s) ? Number(tuning.interval_s) : isNumber(plan.decision_interval_s) ? Number(plan.decision_interval_s) : null;
  const risk = (tuning && tuning.risk) || { per_trade: plan.risk_per_trade, daily_loss: plan.daily_loss, leverage: plan.max_leverage };
  const usd = (fraction) => {
    const value = Number(balance) * Number(fraction);
    return Number(balance) > 0 && Number.isFinite(value) ? ` (about ${value.toFixed(2)} USDC)` : "";
  };

  const rules = [];
  if (preset && preset.name) rules.push(preset.summary ? `${preset.name}: ${preset.summary}` : `${preset.name}'s rules decide if a trade may open now, and which way.`);
  else rules.push("The strategy you choose decides if a trade may open now, and which way.");
  if (tuning) {
    if (DIRECTIONS[tuning.direction]) rules.push(DIRECTIONS[tuning.direction]);
    rules.push(...checkLines(tuning.checks));
  }
  rules.push("These rules are code. The AI cannot change them.");

  const limits = [];
  if (isNumber(risk.per_trade)) limits.push(`Sizes the trade so its stop-loss loses at most ${percent(risk.per_trade)} of the account${usd(risk.per_trade)}.`);
  if (isNumber(risk.leverage)) limits.push(`Keeps the position within ${Number(risk.leverage)}× your balance.`);
  if (isNumber(risk.daily_loss)) limits.push(`Opens nothing new once a day's losses reach ${percent(risk.daily_loss)}${usd(risk.daily_loss)}.`);
  if (Number(plan.cooldown_windows) > 0) limits.push("After a loss it rests before the next trade.");
  limits.push("If the price moved too far while the AI was thinking, the trade is dropped.");
  // `check_drawdown` refuses entries; it does not pause the agent, so an open trade is still looked after.
  if (isNumber(plan.max_drawdown)) limits.push(`If the account falls ${percent(plan.max_drawdown)} from its high, it opens no more trades.`);

  const order = [];
  if (tuning && isNumber(tuning.stop_atr) && isNumber(tuning.take_profit_atr)) {
    const further = tuning.extend_target ? furtherTarget(tuning, options) : null;
    const target = further === null ? `${tuning.take_profit_atr}×` : `${tuning.take_profit_atr}×, or ${further}× when the 4-hour trend agrees`;
    order.push(`With a stop-loss ${tuning.stop_atr}× the hourly move away and a take-profit at ${target}.`);
  } else {
    order.push("With a stop-loss and a take-profit set by the strategy.");
  }
  order.push("The stop-loss rests on Injective, so it works even if our server is down.");
  order.push("The order also locks this decision on Injective, so no one can change it afterwards.");
  order.push(`Injective takes orders only for ${market}, in your one trading account. Nothing can withdraw your funds.`);

  return [
    {
      who: "server",
      title: every === null ? "It reads the market" : `${everyLabel(every)}, it reads the market`,
      lines: [`Our server reads the ${market} price and your account from Injective.`, "If either cannot be read, it decides nothing that time."],
    },
    { who: "server", title: "The rules look for a trade", lines: rules },
    {
      who: "ai",
      title: "The AI picks one of three",
      lines: [
        "Wait, close the open trade, or open the trade the rules allow. Its reason is what you read under Decisions.",
        "It cannot choose the size, the stop-loss, the leverage or the market.",
        "It does not see the chat or the news stories.",
        "If the rules say an open trade should end, it closes whatever the AI chose.",
      ],
    },
    { who: "server", title: "Our server sizes it and checks the limits", lines: limits },
    { who: "chain", title: "The order goes to Injective", lines: order },
  ];
}
