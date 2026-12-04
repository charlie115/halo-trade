// The public record of one account (/record/<address>). Our server hands over the saved records and
// nothing it has worked out. This page checks them, reads Injective itself for what it holds and for
// every fill, and adds the figures up here. The working is in record-model.js.

import { anchorDefinitions } from "./popover.js";
import { txReader } from "./receipt.js";
import { Broken, attribute, checkSeal, fillFromIndexer, newestSeal, readFills, readRecord, sealOf } from "./record-model.js";
import { sealMark } from "./seal.js";
import { bindThemeToggle } from "./theme-toggle.js";

const $ = (id) => document.getElementById(id);

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

const short = (hash, head = 6, tail = 6) => (hash.length > head + tail + 1 ? `${hash.slice(0, head)}…${hash.slice(-tail)}` : hash);

// A day and a time in the reader's own clock, the way the rest of the site writes one.
function when(ms) {
  if (!Number.isFinite(ms)) return "";
  const at = new Date(ms);
  const clock = at.toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit" });
  return `${at.toLocaleDateString("en-GB", { day: "numeric", month: "short" })}, ${clock}`;
}

// Small test-network sums need more places than cents to say anything.
function amount(value) {
  const size = Math.abs(value);
  const places = size !== 0 && size < 0.1 ? 4 : 2;
  return size.toLocaleString("en-US", { minimumFractionDigits: places, maximumFractionDigits: places });
}

// A balance: whole when it is whole, cents when it is not.
const balance = (value) => value.toLocaleString("en-US", { maximumFractionDigits: 2 });

// Money that was won or lost: always signed, in its colour. Zero is neither.
function signed(node, value) {
  const sign = value > 0 ? "+" : value < 0 ? "−" : "";
  node.textContent = `${sign}${amount(value)}`;
  node.classList.toggle("gain", value > 0);
  node.classList.toggle("loss", value < 0);
  return node;
}

function usdc(node) {
  node.append(el("span", "figure-unit", " USDC"));
  return node;
}

const price = (value) => (value === null ? "" : value.toLocaleString("en-US", { maximumFractionDigits: 2 }));
const size = (value) => value.toLocaleString("en-US", { maximumFractionDigits: 6 });

function outLink(href, text, label) {
  const a = el("a", "record-link", `${text} ↗`);
  a.href = href;
  a.target = "_blank";
  a.rel = "noopener noreferrer";
  if (label) a.setAttribute("aria-label", label);
  return a;
}

function setCheck(id, state, ...content) {
  const line = $(id);
  line.dataset.state = state; // wait, ok, open (nothing to hold yet) or bad
  line.replaceChildren(...content);
}

async function getJson(url) {
  const response = await fetch(url, { headers: { Accept: "application/json" } });
  let body = null;
  try {
    body = await response.json();
  } catch {
    // Not JSON: the status says the rest.
  }
  return { status: response.status, body };
}

const STOPPED = {
  user: "Stopped by the owner",
  telegram: "Stopped from Telegram",
  chat: "Stopped in chat",
  superseded: "Ended when the settings changed",
  revoked: "Ended when access was revoked",
  grant_lost: "Stopped: trading access was lost",
  balance_low: "Stopped: the balance was too low",
};

const ENDED = { stop: "Stop-loss", take: "Take-profit", flatten: "Closed by the safety check" };

function endedText(trade) {
  if (trade.state === "open") return "Open";
  const how = trade.ended === "close" ? (trade.closedBy === "agent" ? "Closed by the agent" : "Closed by the owner") : ENDED[trade.ended] || "Closed";
  return trade.state === "part" ? `${how}, in part` : how;
}

const FILL_KIND = { entry: "Opened", stop: "Stop-loss hit", take: "Take-profit hit", close: "Closed", flatten: "Closed by the safety check" };

const FLAGS = {
  overfilled: (trade) =>
    `More was traded under this decision’s order id than it planned (${size(trade.quantity)} against ${size(trade.entry.planned)}). Another order used the same id, so this result is not the agent’s alone.`,
  overclosed: () => "More was closed under this decision’s order id than was opened. Another order used the same id.",
  early: () => "A buy or sell here is dated before its decision was made.",
};

// What Injective calls a fill, in words: one buy or sell it carried out.
const buysAndSells = (count) => (count === 1 ? "one buy or sell" : `${count.toLocaleString("en-US")} buys and sells`);

function whoMade(own, other) {
  if (!other) return own === 1 ? "The agent made it." : "The agent made all of them.";
  if (!own) return other === 1 ? "It was not the agent’s." : "None was the agent’s.";
  return `The agent made ${own.toLocaleString("en-US")}; ${other === 1 ? "one was" : `${other.toLocaleString("en-US")} were`} not the agent’s.`;
}

function fillRow(fill, kind) {
  const row = el("li", "record-fill");
  const at = el("time", "", when(fill.atMs));
  if (Number.isFinite(fill.atMs)) at.dateTime = new Date(fill.atMs).toISOString();
  const what = el("span", "record-fill-kind", kind || (fill.buy ? "Bought" : "Sold"));
  const deal = el("span", "record-fill-deal", `${size(fill.quantity)} at ${price(fill.price)}`);
  const figure = signed(el("span", "record-fill-pnl"), fill.pnl);
  figure.title = "Injective’s profit or loss figure for this buy or sell";
  const fee = el("span", "record-fill-fee", `fee ${amount(fill.fee)}`);
  const id = el("code", "record-fill-id", fill.tradeId);
  id.title = "Injective’s id for this buy or sell";
  row.append(at, what, deal, figure, fee, id);
  return row;
}

// `chain` is what a check against Injective needs: the checked records and a reader of transactions.
function tradeRow(trade, about, chain) {
  const item = el("li");
  const details = el("details", "record-trade");
  if (trade.flags.length) details.dataset.flagged = "true";
  const summary = el("summary", "record-row");
  const opened = el("time", "", when(trade.openedMs ?? trade.entry.decidedMs));
  const side = el("span", "trade-side", `${trade.side === "short" ? "Short" : "Long"} ${size(trade.quantity)}`);
  side.dataset.side = trade.side === "short" ? "short" : "long";
  const path = el("span", "record-path", trade.exitPrice === null ? price(trade.entryPrice) : `${price(trade.entryPrice)} → ${price(trade.exitPrice)}`);
  const ended = el("span", "record-ended", endedText(trade));
  const result = trade.state === "open" ? el("span", "trade-result", "–") : signed(el("span", "trade-result"), trade.result);
  summary.append(opened, side, path, ended, result);

  const body = el("div", "record-detail");
  // Our list names the transaction that carried this decision's fingerprint. Opening the row asks
  // Injective for that transaction, so "locked" here is something this browser read, not our word.
  const seal = sealOf(about.seals, trade.entry.seq);
  const proof = el("p", "record-decision");
  const made = el("span", "", `Decided ${when(trade.entry.decidedMs)}.`);
  const lock = el("span", "record-lock", seal ? "Checking Injective…" : "Not locked on Injective yet.");
  const draw = (locked) => {
    const mark = sealMark(trade.entry.hash, { locked, size: "sm" });
    proof.replaceChildren(...(mark ? [mark] : []), made, lock);
  };
  draw(false);
  if (seal) {
    details.addEventListener("toggle", async () => {
      if (!details.open || details.dataset.checked) return;
      details.dataset.checked = "true";
      const held = await checkSeal(chain.rows, seal, chain);
      if (held.state === "sealed") {
        const term = el("button", "term", "Locked on Injective");
        term.type = "button";
        term.setAttribute("popovertarget", "def-locked");
        lock.replaceChildren(term, Number.isFinite(held.atMs) ? ` at ${when(held.atMs)}, in ` : " in ", outLink(about.explorer_tx + seal.tx_hash, short(seal.tx_hash), `Transaction ${seal.tx_hash} on the explorer`));
        draw(true);
      } else if (held.state === "broken") {
        lock.textContent = `Injective does not match this record. ${held.detail}`;
        lock.classList.add("loss");
      } else {
        lock.textContent = "Couldn’t reach Injective right now. Close and open this row to try again.";
        delete details.dataset.checked;
      }
    });
  }
  body.append(proof);
  for (const flag of trade.flags) body.append(el("p", "step-note caution", FLAGS[flag](trade)));
  if (trade.entry.reason) {
    body.append(el("p", "record-label", "What the agent wrote"), el("p", "record-reason", trade.entry.reason));
  }
  const fills = el("ol", "record-fills");
  fills.append(...trade.fills.map((fill) => fillRow(fill, FILL_KIND[fill.leg])));
  body.append(el("p", "record-label", "Buys and sells, as Injective lists them"), fills);
  body.append(el("p", "record-label", "Its fingerprint"), el("code", "receipt-hash", trade.entry.hash));
  details.append(summary, body);
  item.append(details);
  return item;
}

const every = (seconds) => (seconds % 3600 === 0 ? `${seconds / 3600} h` : `${Math.round(seconds / 60)} min`);
const percent = (fraction) => `${(Number(fraction) * 100).toLocaleString("en-US", { maximumFractionDigits: 2 })}%`;

// A manifest in words. Anything it cannot word is still there in full, in the text under it.
function strategyFacts(manifest) {
  const settings = manifest.settings || {};
  const risk = settings.risk || {};
  const judge = manifest.judge || {};
  const facts = [
    ["Market", `${manifest.market} on Injective ${manifest.network === "mainnet" ? "" : manifest.network}`.trim()],
    ["Rules", `${String(manifest.preset || "").replace(/^./, (first) => first.toUpperCase())}, ${{ long: "long only", short: "short only" }[settings.direction] || "long and short"}`],
    ["Exits", `Stop ${settings.stop_atr}× and target ${settings.take_profit_atr}× the hourly range`],
    ["Decides", `Every ${every(Number(settings.interval_s))}`],
    ["Risk", `${percent(risk.per_trade)} a trade, up to ${risk.leverage}× leverage, ${percent(risk.daily_loss)} a day`],
    ["Who decides", judge.mode === "ai" ? `The rules, and an AI model (${judge.model || "unnamed"}) that can refuse an entry or close early` : `The rules (${judge.mode || "unknown"})`],
  ];
  if (judge.owner_guidance) facts.push(["Owner’s chat", "A rule the owner types in chat can reach it"]);
  return facts;
}

function strategyFold(run) {
  const fold = el("details", "tech run-strategy");
  const summary = el("summary");
  const term = el("button", "term", "Settings");
  term.type = "button";
  term.setAttribute("popovertarget", "def-strategy");
  summary.append(term, " ", el("code", "run-print", short(run.strategy, 8, 8)));
  const facts = el("dl", "receipt-facts");
  for (const [name, value] of strategyFacts(run.manifest)) facts.append(el("dt", "", name), el("dd", "", value));
  const raw = el("div", "receipt-record");
  raw.append(el("p", "receipt-label", "The settings exactly as saved, and their code"), el("pre", "", JSON.stringify(run.manifest, null, 1)), el("code", "receipt-hash", run.strategy));
  fold.append(summary, facts, raw);
  return fold;
}

function runSpan(run) {
  if (run.startedMs === null) return "Started before this record began";
  if (run.stoppedMs === null) return `Running since ${when(run.startedMs)}`;
  return `${when(run.startedMs)} to ${when(run.stoppedMs)}. ${STOPPED[run.stopReason] || "Stopped"}.`;
}

function stat(name, value, definition) {
  const cell = el("div");
  const term = el("dt");
  if (definition) {
    const button = el("button", "term", name);
    button.type = "button";
    button.setAttribute("popovertarget", definition);
    term.append(button);
  } else {
    term.textContent = name;
  }
  cell.append(term, value);
  return cell;
}

function runPane(run, about, fillsRead, chain) {
  const pane = el("section", "pane run");
  pane.dataset.run = String(run.run);
  const head = el("div", "pane-head");
  head.append(el("h3", "", `Run ${run.run}`), el("span", "pane-note", runSpan(run)));
  const stats = el("dl", "trade-stats run-stats");
  const result = fillsRead ? usdc(signed(el("dd", "run-result"), run.result)) : el("dd", "run-result", "–");
  stats.append(
    stat("Result", result, "def-result"),
    stat("Trades", el("dd", "", fillsRead ? String(run.trades.length) : "–")),
    stat("Decisions", el("dd", "", run.decisions.toLocaleString("en-US"))),
  );
  if (run.startEquity !== null) stats.append(stat("Started with", usdc(el("dd", "", balance(run.startEquity)))));
  pane.append(head, stats);
  const open = fillsRead ? run.trades.filter((trade) => trade.state !== "closed").length : 0;
  if (open) pane.append(el("p", "step-note small", open === 1 ? "One trade is still open. Its result is counted when it closes." : `${open} trades are still open. Their results are counted when they close.`));
  if (run.drifted) {
    pane.append(el("p", "step-note caution", `${run.drifted} of these decisions ${run.drifted === 1 ? "was" : "were"} made after the model or a limit changed during the run.`));
  }
  if (fillsRead && run.flagged) {
    pane.append(el("p", "step-note caution", run.flagged === 1 ? "One trade does not match its decision. It is marked below." : `${run.flagged} trades do not match their decisions. They are marked below.`));
  }
  if (run.strategy) pane.append(strategyFold(run));
  if (fillsRead && run.trades.length) {
    const headRow = el("div", "record-row record-head");
    headRow.append(el("span", "", "Opened"), el("span", "", "Trade"), el("span", "", "Prices"), el("span", "", "How it ended"), el("span", "", "Result"));
    const list = el("ol", "record-trades");
    list.append(...[...run.trades].reverse().map((trade) => tradeRow(trade, about, chain)));
    pane.append(headRow, list);
  } else if (fillsRead) {
    pane.append(el("p", "step-note run-empty", run.decisions ? "No trades in this run: every decision so far was to wait." : "No decisions yet."));
  }
  return pane;
}

function showOutside(view) {
  const count = view.outside.fills.length;
  $("record-outside").hidden = count === 0 && view.elsewhere === 0;
  if ($("record-outside").hidden) return;
  $("outside-count").textContent = buysAndSells(count);
  const parts = [];
  if (count) parts.push(`${count === 1 ? "One buy or sell in this account was" : `${count} buys and sells in this account were`} not placed by the agent: the owner’s own, or from before this record began. ${count === 1 ? "It is" : "They are"} not counted in any result.`);
  const more = count ? " more" : "";
  if (view.elsewhere) parts.push(`${view.elsewhere === 1 ? `One${more} buy or sell is` : `${view.elsewhere}${more} buys and sells are`} in another market and not shown.`);
  $("outside-note").textContent = parts.join(" ");
  $("outside-fills").replaceChildren(...[...view.outside.fills].reverse().map((fill) => fillRow(fill)));
}

function drawSeal(hash, locked) {
  const mark = sealMark(hash, { locked, size: "lg" });
  $("record-seal").replaceChildren(...(mark ? [mark] : []));
}

async function readChain(base) {
  const rows = [];
  for (let from = 1; from !== null; ) {
    const { status, body } = await getJson(`${base}/receipts.json?from_seq=${from}`);
    if (status !== 200 || !body || !Array.isArray(body.receipts)) throw new Error(`records unreadable: ${status}`);
    rows.push(...body.receipts);
    from = body.next_seq;
  }
  return rows;
}

async function load() {
  const address = decodeURIComponent(location.pathname.split("/")[2] || "");
  const base = `/record/${encodeURIComponent(address)}`;
  const failed = (text) => {
    $("record-error").textContent = text;
    $("record-error").hidden = false;
  };

  let about;
  try {
    const answer = await getJson(`${base}/about.json`);
    if (answer.status === 404) {
      $("record-lede").hidden = true;
      $("record-none").hidden = false;
      return;
    }
    if (answer.status !== 200 || !answer.body) throw new Error(String(answer.status));
    about = answer.body;
  } catch {
    failed("The record could not be read right now. Reload this page in a minute.");
    return;
  }

  const testnet = about.network !== "mainnet";
  $("network-note").textContent = testnet ? "Test network" : "Injective mainnet";
  $("network-note").dataset.net = testnet ? "testnet" : "mainnet";
  $("network-note").hidden = false;
  $("record-testnet").hidden = !testnet;
  const account = $("record-account");
  account.replaceChildren(`${about.market}, account `, el("code", "", short(about.inj_address, 8, 6)));
  account.title = about.inj_address;
  account.hidden = false;
  $("record-lede").textContent = "Every figure below is read from Injective by your browser. HaloTrade cannot change it.";
  $("record-checks").hidden = false;
  $("how-about").href = `${base}/about.json`;
  $("how-receipts").href = `${base}/receipts.json`;
  $("record-how").hidden = false;

  // 1. The records: every fingerprint and every link, worked out here.
  let rows;
  let record;
  try {
    rows = await readChain(base);
    record = await readRecord(rows);
  } catch (error) {
    if (error instanceof Broken) setCheck("check-records", "bad", `This record was changed after it was saved. ${error.message}`);
    else setCheck("check-records", "bad", "The records could not be read right now. Reload this page in a minute.");
    setCheck("check-injective", "wait", "Not checked.");
    setCheck("check-fills", "wait", "Not checked.");
    return;
  }
  const count = record.receipts;
  setCheck(
    "check-records", "ok",
    count === 0 ? "Nothing saved yet: the agent has not been started." : count === 1 ? "Nothing was changed: the one saved entry is as it was." : `Nothing was changed: all ${count.toLocaleString("en-US")} saved entries are as they were.`,
  );

  // 2. What Injective holds: the memo of the newest transaction that carried a fingerprint.
  const chain = { rows, readTx: txReader({ explorer: about.explorer_api, rest: about.lcd }), prefix: about.prefix, subaccount: about.subaccount };
  const held = newestSeal(about.seals);
  if (held === null) {
    if (record.head) drawSeal(record.head.hash, false);
    setCheck("check-injective", "open", count ? "Not locked on Injective yet. It locks with the agent’s first order." : "Nothing to lock yet.");
  } else {
    const heldRow = rows[held.seq - 1];
    if (heldRow) drawSeal(heldRow.hash, false);
    const seal = await checkSeal(rows, held, chain);
    if (seal.state === "sealed") {
      drawSeal(heldRow.hash, true);
      const later = count - held.seq;
      setCheck(
        "check-injective", "ok",
        `Locked on Injective${Number.isFinite(seal.atMs) ? ` on ${when(seal.atMs)}` : ""}, with everything saved before it. `,
        outLink(about.explorer_tx + held.tx_hash, "View on Injective", `Transaction ${held.tx_hash} on the explorer`),
        later === 0 ? "" : later === 1 ? " The newest entry locks with the next order." : ` The newest ${later} entries lock with the next order.`,
      );
    } else if (seal.state === "broken") {
      setCheck("check-injective", "bad", `Injective does not match this record. ${seal.detail}`);
    } else {
      setCheck("check-injective", "wait", "Couldn’t reach Injective right now. Reload this page in a minute.");
    }
  }

  // 3. The fills, from Injective's own trade history, given to the decisions their order ids name.
  let view = null;
  try {
    const read = await readFills(about.trades_api, about.subaccount);
    const fills = read.rows.map((row) => fillFromIndexer(row, about.quote_decimals));
    view = attribute(record, fills, { marketId: about.market_id });
    const own = view.runs.reduce((total, run) => total + run.fills, 0);
    const other = view.outside.fills.length;
    const total = own + other;
    const text = total ? `Injective lists ${buysAndSells(total)} for this account. ${whoMade(own, other)}` : "Injective lists no buys or sells for this account yet.";
    setCheck("check-fills", "ok", read.complete ? text : `${text} Only the newest ${read.rows.length.toLocaleString("en-US")} were read.`);
  } catch {
    setCheck("check-fills", "wait", "Couldn’t read this account’s trades from Injective right now. Reload this page in a minute.");
  }

  const runs = view ? view.runs : record.runs.map((run) => ({ ...run, trades: [], fills: 0, result: 0, flagged: 0 }));
  $("record-runs").replaceChildren(...[...runs].reverse().map((run) => runPane(run, about, view !== null, chain)));
  if (view) showOutside(view);
}

bindThemeToggle();
anchorDefinitions();
load();
