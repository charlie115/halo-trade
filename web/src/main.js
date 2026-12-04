import { Network, getNetworkEndpoints } from "@injectivelabs/networks";
import { api, call, getCandles, getConfig, getMarketReadiness, getStrategy, postBacktest, ApiError } from "./api.js";
import { fetchLatestBlock } from "./lcd.js";
import { createBacktest, replayEquity } from "./backtest.js";
import { aggregate, drawLadder, shape } from "./chart.js";
import { DEFAULT_INDICATORS, INDICATORS, createPriceChart } from "./pricechart.js";
import { mergeBar, openLive } from "./live.js";
import {
  GAS_DEPOSIT,
  GAS_GRANT,
  GAS_REVOKE,
  GAS_WITHDRAW,
  assembleTx,
  buildDepositMsg,
  buildGrantMsgs,
  buildRevokeMsgs,
  buildTypedData,
  buildWithdrawMsg,
  feeFor,
  fromBaseUnits,
  grantExpiryUnix,
  toBaseUnits,
} from "./tx.js";
import { GuardError, assertChallengeMatches, identityFor, verifyServerConfig } from "./guard.js";
import { bindThemeToggle } from "./theme-toggle.js";
import { createChat } from "./chat.js";
import { requestedView } from "./chat-navigation.js";
import { createAgentVoice } from "./agent-voice.js";
import { GROUPS, applyChoice, edited, everyLabel, fieldsFor, sanitize, stable } from "./tune.js";
import { WHO, flowSteps } from "./flow.js";
import { connectWallet, ensureEvmChain, getProvider, personalSign, readyWallet, reownOptions, shortAddress, signTypedData, useWalletPolicy, walletAppName, WalletError } from "./wallet.js";
import { chooseWallet } from "./wallet-picker.js";
import { mountWalletWait } from "./wallet-wait.js";
import { broadcast, fetchAccount, fetchBankBalance, fetchBaseFee, fetchLatestHeight } from "./lcd.js";
import { checkReceipt, txReader } from "./receipt.js";
import { sealMark } from "./seal.js";
import { rollText } from "./motion.js";
import { fillWithSupport } from "./support.js";
import { anchorDefinitions } from "./popover.js";
import { forgetTrial, readTrial } from "./private-trial.js";
import { createPublish } from "./publish.js";
import { createBring, createBringCard } from "./bring.js";
import { chipOf, strategyFromQuery, withOwnLimits } from "./strategy-model.js";
import { createRounds } from "./rounds.js";

const SESSION_KEY = "halo-trade-session";
const TIMEOUT_BLOCKS = 600n;
const STATUS_POLLS = 15;
const STATUS_POLL_MS = 2000;
const AGENT_POLL_MS = 20000;
let bookCondition = null;
let bookExpires = 0;
let bookPending = false;
let bookTimer = null;

function marketWait() {
  if (!bookCondition) return "";
  if (bookCondition === "unknown" || Date.now() >= bookExpires) return "Waiting for fresh market prices.";
  return bookCondition === "thin" ? "Waiting for more buyers and sellers near the current price." : "";
}

async function checkMarketReadiness() {
  clearTimeout(bookTimer);
  if (state.demo || state.config?.network !== "testnet" || document.hidden || bookPending) return;
  bookPending = true;
  const started = Date.now();
  try {
    const reading = await getMarketReadiness();
    bookCondition = reading.book;
    bookExpires = started + reading.valid_for_ms;
  } catch {
    bookCondition = "unknown";
  } finally {
    bookPending = false;
    render();
    if (!document.hidden) bookTimer = setTimeout(checkMarketReadiness, AGENT_POLL_MS);
  }
}
const DEMO_REPLY_MS = 450; // the example answers from the page; the pause is the only thing that is acted
const CANDLES_POLL_MS = 60000;
const DAY_MS = 86_400_000;
// The candle lengths the chart offers, and what each is called on its button.
const INTERVALS = { "1m": 60_000, "5m": 300_000, "15m": 900_000, "1h": 3_600_000, "4h": 14_400_000, "1d": DAY_MS };
const INTERVAL_NAMES = { 60000: "1m", 300000: "5m", 900000: "15m", 3600000: "1H", 14400000: "4H", [DAY_MS]: "1D" };
// The dashboard's pages, each with its own address (#chart, ...). The first is the default.
const VIEWS = ["overview", "chart", "trades", "insights", "backtest", "account"];
const LIVE_VIEWS = ["overview", "chart"]; // the pages that show the price, so the only ones that keep a socket open
const DEMO_TICK_MS = 1500;
const DEMO_MARKET_WAIT_MS = 6000; // the example waits this long for the real market, then makes its own
const DEMO_MARK_MS = 2000; // the example's open position is valued again at the live price this often

function viewFromHash() {
  const name = window.location.hash.slice(1);
  return VIEWS.includes(name) ? name : null;
}
const ZOOM_STEP = 0.7;
const DEMO_PATH = "/demo";
const ENTRY_MATCH_MS = 20 * 60 * 1000; // a trade and the decision that opened it
const USDC_DECIMALS = 6;
const NOT_READ = "Could not read";
const DELAYED_AFTER_MS = 5 * 60 * 1000; // past this, "due" would hide an agent that has stuck
const DECISION_ROWS = 10;
// The stop-loss goes on within seconds of an entry. Missing for longer than this, it is an alarm.
const STOP_PLACING_MS = 60_000;
const CHAIN_STALL_MS = 120_000; // Injective makes a block about every second: two minutes without one is a halt
const CHAIN_CHECK_MS = 60_000;
const MOMENT_MS = 24 * 60 * 60 * 1000; // a trade's end is news on the overview for a day, until dismissed
const OUTCOME_LABELS = {
  hold: "Held",
  entered: "Opened",
  closed: "Closed",
  rejected: "Blocked",
  skipped: "Skipped",
  no_decision: "Could not decide",
  unknown: "Result unknown",
};
// Every code a decision can carry, in plain words. The code itself stays one click away.
const CODE_LINES = {
  GRANT_MISSING: "Trading access is missing or has expired.",
  GRANTEE_LOW_GAS: "Our server could not pay the network fee.",
  MARKET_UNAVAILABLE: "Market data could not be read.",
  STALE_OBSERVATION: "Market data was out of date.",
  STALE_DECISION: "The price moved before the order could go out.",
  INVALID_INTENT: "The order was not valid.",
  POSITION_OPEN: "A trade was already open.",
  NO_POSITION: "There was no open trade to close.",
  WINDOW_USED: "Already traded in this 15-minute window.",
  COOLDOWN: "Waiting after a recent loss.",
  DAILY_LOSS_LIMIT: "Today's loss limit was reached.",
  DRAWDOWN_LIMIT: "The overall loss limit was reached.",
  OVER_CAP: "The balance is above the trading limit.",
  TP_TOO_CLOSE: "The take-profit was too close to cover costs.",
  SIZE_TOO_SMALL: "The order would be too small.",
  BALANCE_TOO_LOW: "The balance is too low to trade.",
  BOOK_TOO_THIN: "Not enough buyers and sellers in the market.",
  TICKET_EXPIRED: "The order expired before it went out.",
  TICKET_USED: "That order had already been sent.",
  TICKET_NOT_FOUND: "The order could not be found.",
  RATE_LIMITED: "Too many requests at that moment.",
  CHAIN_REJECTED: "Injective refused the order.",
  SIGNER_BUSY: "Many orders were waiting to go out at that moment, so this trade was not opened.",
  STOP_FAILED_FLATTENED: "The stop-loss could not be set, so the trade was closed.",
  OUTCOME_UNKNOWN: "The order was sent; Injective has not confirmed it yet.",
  UNAUTHORIZED: "This wallet's access was not accepted.",
  PAUSED: "The agent was stopped during this check.",
  INTERNAL: "Something went wrong on our server.",
  BAD_PRESET: "The chosen strategy was not available.",
  RUN_CHANGED: "The agent was restarted during this check.",
  CYCLE_TIMEOUT: "This check took too long.",
  LLM_NOT_CONFIGURED: "The AI is not available right now.",
  LLM_BUDGET: "Today's AI usage limit was reached.",
  LLM_MALFORMED: "The AI answer was not usable.",
  LLM_TIMEOUT: "The AI model took too long to answer.",
  LLM_ERROR: "The AI model could not answer.",
  SETUP_NOT_MET: "The strategy's rules were not met.",
};
// What the agent looked up, how the market read, and why a past trade came to mind, in plain words.
const TOOL_LABELS = {
  candles_summary: "Price charts",
  derivatives: "Funding fees and open bets",
  orderbook: "Buy and sell orders",
  market_brief: "Market read",
  event_calendar: "Event calendar",
  position_detail: "Open position",
  similar_trades: "Similar past trades",
  my_lessons: "Past lessons",
  my_performance: "Past results",
};
const BIAS_LABELS = { bullish: "Leaning up", bearish: "Leaning down", mixed: "Mixed", neutral: "Neutral" };
const EVENT_RISK_LABELS = { none: "Calm", elevated: "Elevated", high: "High" };
const THEME_LABELS = {
  etf_flows: "ETF flows",
  regulation: "Regulation",
  macro_rates: "Interest rates",
  security_incident: "Security incident",
  exchange_issue: "Exchange issue",
  stablecoin: "Stablecoins",
  institutional: "Institutions",
  geopolitics: "Geopolitics",
  other: "Other",
};
const WAKE_LABELS = { price_move: "Checked early, the price moved fast", near_stop: "Checked early, price near the stop-loss", owner: "You asked for this in the chat" };
const TREND_LABELS = { up: "Up", down: "Down", flat: "Flat" };
const percentValue = (value) => signedPct(value);
const CHECK_LABELS = {
  trend: { label: "1h trend", value: (value) => TREND_LABELS[value] },
  higher_timeframe: { label: "4h trend", value: (value) => TREND_LABELS[value] },
  momentum_1h: { label: "1h move", value: percentValue },
  momentum_4h: { label: "4h move", value: percentValue },
  stretched: { label: "24h move vs usual", value: (value) => `${Number(value).toFixed(1)}×` },
  volatility: { label: "Volatility", value: (value) => `${Number(value).toFixed(2)}× normal` },
  event_risk: { label: "News risk", value: (value) => EVENT_RISK_LABELS[value] },
  fomc: { label: "Next Fed decision", value: (value) => `in ${Math.round(Number(value))} h` },
  funding: { label: "Funding fee", value: (value) => bps(value) },
  direction: { label: "Direction", value: (value) => (value === "short" ? "Short only" : "Long only") },
};
const MATCH_LABELS = { side: "side", trend: "trend", volatility: "volatility", funding: "funding", bias: "market read", preset: "strategy" };
const FEED_HOSTS = ["cointelegraph.com", "decrypt.co", "www.theblock.co", "www.federalreserve.gov", "mktnews.net"];
const OUTCOME_LINES = {
  no_decision: "The agent could not reach a decision.",
  rejected: "The order was refused.",
  skipped: "This check was skipped.",
  unknown: "The order was sent; its result is not confirmed yet.",
};

const $ = (id) => document.getElementById(id);

const state = {
  config: null,
  checked: null, // what the guard let through from config; the only source for anything signed
  rest: null,
  eth: null,
  inj: null,
  sub: null,
  session: null,
  sessionExpires: 0,
  verified: false,
  userStatus: null,
  balance: 0,
  walletUsdc: null,
  grantOk: false,
  grantExpiresMs: null,
  busy: false,
  revoked: false,
  chainRevokeOffer: false,
  agent: null, // the last /onboard/agent body that was read successfully
  agentReadFailed: false,
  retrying: false, // a "Try again" read is on its way
  agentReadMs: 0,
  agentTicket: 0, // only the newest read may write
  equityRead: false,
  sessionLost: false, // the panel was showing when the session ended
  closing: false, // the close confirmation is open
  closeKey: "", // which position that confirmation is about
  telegramLink: null, // { url, expiresMs } from the last link request
  decisionsKey: "",
  marketKey: "",
  revokeAsk: false, // the "position stays open" question is showing, before any signature
  revokedPosition: false, // after revoke: true, null (could not be read), "closed", "flat" or false
  revokedAgent: null, // after revoke: the last read with its open trade, kept with its time
  lastAvailable: null, // after revoke: the money available as last read, and when
  lastAvailableMs: 0,
  overLimit: false, // a start was refused for holding too much: the withdrawal is the main step
  revokedCloseAsk: false,
  grantRemoved: false, // the on-chain grant is gone, so our server can no longer close anything
  setupOpen: null, // the Setup row, once the viewer has chosen. Null: open only if a step needs them
  decisionRows: DECISION_ROWS,
  statusKey: "",
  tradesKey: "",
  chartKey: "",
  available: null, // what /onboard/status says can be withdrawn, as sent
  withdrawOpen: false,
  demo: false,
  demoLive: false, // the example is on the real market: real candles, a live socket, its own trades on them
  demoBacktest: null, // the example account's made-up replay
  candleSource: storedCandleSource(), // "binance": the server's usual candles; "injective": Injective's own chart
  candleSetsBySource: { binance: {}, injective: {} }, // the last /onboard/candles body read, by source and length
  candleSets: {}, // the chosen source's, by candle length
  candlesRead: {}, // when each source and length was last asked for
  chartInterval: "1h",
  indicators: storedIndicators(), // the indicators drawn on the chart, kept in this browser
  chartExpanded: false,
  priceChartKey: "",
  priceChartTip: "", // the newest bar and price last drawn, so a live bar redraws the chart in place
  view: viewFromHash() || VIEWS[0], // the dashboard page shown
  viewPicked: viewFromHash() !== null, // the viewer chose a page, so a setup step that needs them does not take over
  viewAuto: false, // setup took over once already
  nowKey: "",
  liveState: "off", // the live bar socket: "live", "down" (trying again) or "off"
  liveBars: {}, // the newest bar the socket sent, by source and length, kept over a slower read of the same bar
  selectedKey: null, // the decision whose halo is showing on the chart
  tuning: {}, // this wallet's own settings by preset id, once it has changed or stored any
  presetAuto: null, // the preset chosen for the owner (the recommended one), until they or the wallet choose
  tuneKey: "", // what the settings editor last drew
  settingsKey: "",
  demoChat: null, // the example's scripted answers, loaded with the example
};
state.candleSets = state.candleSetsBySource[state.candleSource];
let pollTimer = null;
let chartView = null; // the price chart's controls (pricechart.js), made the first time it has candles to draw
let chat = null;
let agentVoice = null; // the agent's face and voice in the chat panel (agent-voice.js)

const COPY = {
  NO_WALLET: "No wallet found.",
  NO_ACCOUNT: "Unlock your wallet and try again.",
  CONNECT_REJECTED: "You closed the connection request. Try again.",
  SIGN_REJECTED: "You rejected the signature. Nothing was sent.",
  SWITCH_REJECTED: "Accept the network switch in your wallet and try again.",
  WALLET_ERROR: "Your wallet returned an error. Try again.",
  REQUEST_PENDING: "Open your wallet and finish the waiting request, then try again.",
  NO_CHAIN_ACCOUNT: "This wallet has no Injective account yet. First send it your USDC and a little INJ (for network fees).",
  NO_CHAIN_ACCOUNT_PAID: "This wallet has no Injective account yet. Bring or send USDC to it first; the network fees are on us.",
  LCD_ERROR: "Could not reach the Injective network. Check your connection and try again.",
  TX_FAILED: "Injective rejected it. Nothing moved except the network fee, if any.",
  NONCE_INVALID: "That request expired. Try again.",
  BAD_SIGNATURE: "That signature does not match this wallet. Connect the right wallet and try again.",
  SESSION_REQUIRED: "You were signed out. Sign in again in step 1.",
  BALANCE_EMPTY: "Your agent's account is empty. Deposit USDC in step 2 first.",
  OVER_MAX_DEPOSIT: "Your agent's account is over the deposit limit. Withdraw the extra to continue.",
  BELOW_MIN_DEPOSIT: "Your agent's account is under the minimum deposit. Add USDC in step 2 to continue.",
  GRANT_MISSING: "Trading access is not active yet. Allow it in step 3, then try again.",
  IN_ROUNDS: "This wallet is in the hourly rounds. Leave them in the round card first: the agent and the rounds never trade one wallet.",
  USERS_FULL: "All wallet slots are full. Check back later.",
  NOT_INVITED: "This site is invite only, and this wallet is not on the list.",
  USER_NOT_FOUND: "No account exists for this wallet yet. Finish the four steps first.",
  BAD_STATE: "That action does not apply to this wallet right now. Reload and check its status.",
  CHAIN_UNAVAILABLE: "The server could not reach Injective. Try again in a minute.",
  NETWORK_DISABLED: "New sign-ups are paused right now.",
  GRANTEE_UNAVAILABLE: "The server has no trading key configured yet. Try again later.",
  AGENT_UNAVAILABLE: "The agent is not available on this server yet.",
  BAD_PRESET: "That strategy is not available. Reload and choose again.",
  BAD_TUNING: "Those settings are not available. Reload and choose again.",
  OVER_CAP: "This wallet holds more than the agent may trade with. Withdraw the extra to continue.",
  NO_POSITION: "There is no open trade.",
  TELEGRAM_UNAVAILABLE: "Telegram is not available on this server.",
  TELEGRAM_ALREADY_LINKED: "This wallet already has a Telegram chat. Disconnect it first.",
  SERVER_ERROR: "The server could not do that. Try again in a minute.",
  CLOSE_SIGN_IN: "Your session ended. Press Close position to sign in again.",
  WITHDRAW_OVER: "That is more than is available to withdraw.",
  BAD_LINK: "The server sent a link this page will not open.",
  TOO_MANY_PENDING: "Too many sign-in requests are pending. Try again in a few minutes.",
  RATE_LIMITED: "Too many requests from your connection. Wait a minute and try again.",
  INVALID_REQUEST: "The server refused that request. Reload the page and try again.",
  NETWORK: "Could not reach the server. Check your connection and try again.",
  AMOUNT_INVALID: "Enter a USDC amount like 50 or 50.5.",
  AMOUNT_ZERO: "Enter an amount above zero.",
  AMOUNT_OVER: "That would put your agent's account over the deposit limit.",
  AMOUNT_BELOW_MIN: "That would leave your agent's account under the minimum deposit.",
  CONFIG_REFUSED: "This page refused the server's settings because they look wrong. Nothing was signed. Do not continue. Tell us on Discord.",
  IDENTITY_MISMATCH: "The server answered with a different address than your wallet's. Nothing was signed. Do not continue. Tell us on Discord.",
  CHALLENGE_REFUSED: "The server sent a sign-in request that does not match this site. Nothing was signed. Do not continue. Tell us on Discord.",
  CHAT_FAILED: "The message could not be sent. Try again.",
};

function message(error, fallback) {
  if (error instanceof WalletError || error instanceof ApiError || error instanceof GuardError) return COPY[error.code] || fallback;
  return fallback;
}

function actionMessage(error) {
  return message(error, error instanceof ApiError ? COPY.SERVER_ERROR : COPY.WALLET_ERROR);
}

function bindText(name, value) {
  document.querySelectorAll(`[data-bind="${name}"]`).forEach((node) => {
    node.textContent = value;
  });
}

function stepEl(name) {
  return $(`step-${name}`);
}

function setStep(name, stepState, status) {
  const el = stepEl(name);
  el.dataset.state = stepState;
  el.querySelector("[data-status]").textContent = status;
  const toggle = el.querySelector("[data-toggle]");
  if (toggle) {
    toggle.hidden = stepState !== "done";
    if (stepState !== "done") el.classList.remove("open");
    toggle.textContent = el.classList.contains("open") ? "Hide" : toggle.dataset.label;
  }
}

function showError(scope, text, tone = text === COPY.SIGN_REJECTED ? "neutral" : "", error = null) {
  const el = (typeof scope === "string" ? stepEl(scope) : scope).querySelector("[data-error]");
  el.classList.toggle("is-caution", tone === "caution");
  el.classList.toggle("is-neutral", tone === "neutral");
  showErrorDetail(el, text ? error : null);
  if (!text) {
    el.hidden = true;
    el.textContent = "";
    return;
  }
  el.hidden = false;
  fillWithSupport(el, text);
}

// A wallet's own code and words for the error above, in a closed "Details" right after it.
function showErrorDetail(el, error) {
  const detail = error instanceof WalletError ? error.detail : null;
  let box = el.nextElementSibling && el.nextElementSibling.matches("[data-error-detail]") ? el.nextElementSibling : null;
  if (!detail) {
    if (box) box.hidden = true;
    return;
  }
  if (!box) {
    box = node("details", "error-detail");
    box.dataset.errorDetail = "";
    box.append(node("summary", "", "Details"), node("p"));
    el.after(box);
  }
  box.hidden = false;
  box.open = false;
  box.querySelector("p").textContent = `Wallet code ${detail.code || "none"}${detail.message ? `: ${detail.message}` : ""}`;
}

function showNote(name, text) {
  const el = stepEl(name).querySelector("[data-note]");
  el.hidden = !text;
  el.textContent = text || "";
}

function saveSession() {
  try {
    sessionStorage.setItem(SESSION_KEY, JSON.stringify({ eth: state.eth, session: state.session, expires: state.sessionExpires }));
  } catch {
    // Storage may be unavailable; the user just re-signs after a reload.
  }
}

function clearSession() {
  state.session = null;
  state.verified = false;
  if (bring) bring.update();
  try {
    sessionStorage.removeItem(SESSION_KEY);
  } catch {
    // Same as above.
  }
}

function formatUsdc(value) {
  const number = Number(value);
  if (!Number.isFinite(number)) return "0 USDC";
  return `${number.toLocaleString("en-US", { maximumFractionDigits: 2 })} USDC`;
}

function formatDate(ms) {
  return new Date(ms).toLocaleDateString("en-GB", { day: "numeric", month: "short", year: "numeric" });
}

function balanceOk() {
  const min = Number(state.config.min_deposit_usd);
  const max = Number(state.config.max_deposit_usd);
  return state.balance >= min && state.balance <= max;
}

function setBusy(busy) {
  state.busy = busy;
  document.querySelectorAll("button, input[name='preset']").forEach((control) => {
    control.disabled = busy;
  });
  lockTune(busy);
  syncStart();
  if (chat) chat.sync(); // after every button was switched back on, the chat sets its own again
  if (bring) bring.sync();
  if (agentVoice) agentVoice.sync();
}

function chosenPreset() {
  const input = document.querySelector("input[name='preset']:checked");
  return input ? input.value : null;
}

const RECOMMENDED_PRESET = "trend";

function presetInput(id) {
  return document.querySelector(`input[name='preset'][value="${CSS.escape(id)}"]`);
}

/** What the server offers for a preset's settings, or null where it sends none (the example account). */
function tuningSpec(id = chosenPreset()) {
  const preset = id === null ? null : (state.config.presets || []).find((entry) => entry.id === id);
  const spec = preset && preset.tuning;
  const whole = spec && spec.defaults && spec.options && spec.defaults.checks && spec.options.checks && spec.defaults.risk && spec.options.risk;
  return whole ? spec : null;
}

/** The settings the chosen preset would start with: this wallet's own, or the preset as designed. */
function chosenTuning() {
  const spec = tuningSpec();
  if (!spec) return undefined;
  return state.tuning[chosenPreset()] || spec.defaults;
}

function syncStart() {
  $("start-btn").disabled = state.busy || !state.config || !state.config.agent_available || !chosenPreset();
  if (state.config && state.checked) renderGuards(); // the promises follow the settings as they change
  // Right after a revoke, removing the trading access is the page's one main step, not starting again.
  $("start-btn").classList.toggle("primary", !(state.revoked && !state.grantRemoved) && !state.overLimit);
  if (state.config) {
    renderTune();
    renderPlan();
  }
  if (setupBacktest) setupBacktest.refresh();
  if (setupPublish) setupPublish.refresh();
}

// Two places to replay a strategy on past prices: before starting, with what is chosen, and on the
// dashboard, with what the agent runs. The example account answers from made-up data.
let setupBacktest = null;
let dashBacktest = null;

function setupReplay() {
  const preset = chosenPreset();
  if (!preset || state.demo || !state.config) return null;
  const tuning = chosenTuning();
  return { preset, ...(tuning ? { tuning } : {}), equity: replayEquity(state.equityRead ? state.balance : null) };
}

function dashReplay() {
  const { agent } = state;
  if (!agent || !agent.preset) return null;
  const start = agent.performance && agent.performance.start_equity;
  return { preset: agent.preset, ...(agent.tuning ? { tuning: agent.tuning } : {}), equity: replayEquity(start || (state.equityRead ? state.balance : null)) };
}

// "Publish as a strategy": before starting, what is chosen; on the dashboard, what runs.
let setupPublish = null;
let dashPublish = null;

function signedIn() {
  return state.verified && state.session && !state.demo && !state.sessionLost ? { eth: state.eth, session: state.session } : null;
}

// "Bring USDC from another chain", in the deposit step, when the server offers it (config.bridge).
let bring = null;

function bindBring() {
  bring = createBring($("bring"), {
    who: () => (state.config && state.config.bridge ? signedIn() : null),
    // What the wallet on Injective still lacks for the smallest deposit. Null until both balances were read.
    lacking: () => (state.equityRead && state.walletUsdc !== null ? Math.max(0, Number(state.config.min_deposit_usd) - state.balance - state.walletUsdc) : null),
    // What the trading account still has room for, less what already waits in the wallet: an amount when nothing is lacking.
    room: () => (state.equityRead ? Math.max(0, Number(state.config.max_deposit_usd) - state.balance - (state.walletUsdc || 0)) : 0),
    onLacking: (yes) => stepEl("deposit").classList.toggle("lacks-funds", yes),
    onSessionEnd: () => sessionEnded(),
    onArrived: async (transfer) => {
      await refreshWalletBalance();
      const plan = depositPlan(Number(transfer.amount_out));
      if (!$("amount-input").value && plan.usd > 0) $("amount-input").value = String(plan.usd);
      showNote("deposit", plan.note);
    },
  });
}

/** After a transfer in arrived: how much can go into the trading account now, {usd, note}. What is in
 * the wallet on Injective counts, not only what arrived (the balance may not show the arrival yet: then
 * what arrived). `usd` is 0 when even all of it leaves the account under its minimum (`short`) or the
 * account is full; `note` says why, or what stays in the wallet when the account cannot take it all. */
function depositPlan(arrived) {
  const min = Number(state.config.min_deposit_usd);
  const max = Number(state.config.max_deposit_usd);
  const cents = (value) => Math.floor(value * 100 + 1e-9) / 100;
  const held = Math.max(Number(state.walletUsdc) || 0, Number(arrived) || 0);
  const room = Math.max(0, max - state.balance);
  if (room < 0.01) return { usd: 0, short: false, note: `Your trading account already holds its ${max} USDC limit, so this stays in your wallet on Injective.` };
  const usd = cents(Math.min(held, room));
  if (state.balance + usd < min) {
    const exact = (value) => `${Number(Math.max(value, 0.000001).toFixed(6))} USDC`; // not rounded to cents: 49.999668 is not 50
    return { usd: 0, short: true, note: `Your wallet has ${exact(held)} on Injective now, ${exact(min - state.balance - held)} short of the ${min} USDC minimum deposit. Bring a little more, then deposit.` };
  }
  if (held - usd >= 0.01) {
    return { usd, short: false, note: `Your trading account holds up to ${max} USDC, so ${formatUsdc(usd)} can go in now. The other ${formatUsdc(cents(held - usd))} stays in your wallet on Injective.` };
  }
  return { usd, short: false, note: "" };
}

// The chat's card for a transfer in (assistant's propose_bring): the same transfer as the block, and
// once it has arrived, the deposit into the trading account, signed like the Deposit button's.
function bringCard(wanted) {
  if (!bring || state.demo) return null;
  return createBringCard(bring, wanted, {
    depositPlan,
    deposit: async (usd) => {
      try {
        await depositUsd(String(usd));
      } catch (error) {
        throw new Error(txMessage(error));
      }
      render();
    },
    open: () => {
      openDeposit();
      $("bring").open = true;
      $("bring").scrollIntoView({ block: "center" });
    },
  });
}

function bindPublish() {
  setupPublish = createPublish($("setup-publish"), {
    choice: () => {
      const preset = chosenPreset();
      const spec = preset ? tuningSpec(preset) : null;
      return spec ? { preset, tuning: chosenTuning(), designed: spec.defaults } : null;
    },
    signedIn,
  });
  dashPublish = createPublish($("dash-publish"), {
    choice: () => {
      const { agent } = state;
      const spec = agent && agent.preset ? tuningSpec(agent.preset) : null;
      return spec && agent.tuning ? { preset: agent.preset, tuning: agent.tuning, designed: spec.defaults } : null;
    },
    signedIn,
    label: "Publish your agent's settings",
  });
}

function bindBacktests() {
  setupBacktest = createBacktest($("setup-backtest"), {
    request: setupReplay,
    run: postBacktest,
    intro: "See what these rules would have done on past prices.",
    primary: false, // Start agent is this step's main button
  });
  dashBacktest = createBacktest($("dash-backtest"), {
    request: dashReplay,
    // The example on the real market asks the server's public replay, like anyone may; the made-up one makes its own.
    run: (payload) => (state.demo && !state.demoLive ? Promise.resolve(state.demoBacktest(payload)) : postBacktest(payload)),
    replay: true,
  });
}

function walletExists() {
  return state.userStatus === "active" || state.userStatus === "paused";
}

// Without a read, only `active` proves the wallet started. A wallet still `paused` may never have.
function hasStarted() {
  return state.agent ? Boolean(state.agent.preset) : state.userStatus === "active";
}

function isRunning() {
  return state.userStatus === "active" && hasStarted();
}

function presetName(id) {
  const preset = (state.config.presets || []).find((entry) => entry.id === id);
  return preset ? preset.name : id || "";
}

function setText(el, text) {
  if (el.textContent !== text) el.textContent = text;
}

function showFact(id, visible) {
  const value = $(id);
  value.hidden = !visible;
  value.previousElementSibling.hidden = !visible;
}

function setFact(id, text) {
  showFact(id, text !== null);
  if (text !== null) setText($(id), text);
}

function clockTime(ms) {
  return new Date(ms).toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit" });
}

function decisionTime(ms) {
  const when = new Date(ms);
  if (when.toDateString() === new Date().toDateString()) return clockTime(ms);
  return `${when.toLocaleDateString("en-GB", { day: "numeric", month: "short" })} ${clockTime(ms)}`;
}

const sameDay = (a, b) => new Date(a).toDateString() === new Date(b).toDateString();

// "18 Nov 13:45 to 16:45" within a day, "18 Nov 23:45 to 19 Nov 02:09" across midnight, and plain
// times when both are today.
function timeRange(fromMs, toMs) {
  if (sameDay(fromMs, toMs)) return `${decisionTime(fromMs)} to ${clockTime(toMs)}`;
  const dated = (ms) => `${new Date(ms).toLocaleDateString("en-GB", { day: "numeric", month: "short" })} ${clockTime(ms)}`;
  return `${dated(fromMs)} to ${dated(toMs)}`;
}

function amount(value) {
  return Number(value).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}

function money(value) {
  return `${amount(value)} USDC`;
}

// The sign of an amount as it is shown, to the cent: 0.004 reads 0.00, neither a gain nor a loss.
function centsSign(value) {
  return Math.sign(Math.round(Number(value) * 100));
}

function toneOf(value) {
  const sign = centsSign(value);
  return sign > 0 ? "gain" : sign < 0 ? "loss" : "";
}

function signedMoney(value) {
  const number = Number(value);
  const sign = centsSign(number);
  return `${sign < 0 ? "\u2212" : sign > 0 ? "+" : ""}${money(Math.abs(number))}`;
}

function price(value) {
  return Number(value).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 4 });
}

// A quote, the price shown large: two places once it is in the thousands, so it does not flicker in length.
function quotePrice(value) {
  return Number(value) >= 1000 ? Number(value).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 }) : price(value);
}

function positionLine(position) {
  const side = position.side === "short" ? "Short" : "Long";
  return `${side} ${quantity(position.quantity)} ${asset()} at ${price(position.entry_price)}`;
}

function quantity(value) {
  return Number(value).toLocaleString("en-US", { maximumFractionDigits: 6 });
}

// A value the server does not have is null, and Number(null) is 0: never let that through.
function known(value) {
  return value !== null && value !== undefined && value !== "" && Number.isFinite(Number(value));
}

function node(tag, className, text) {
  const made = document.createElement(tag);
  if (className) made.className = className;
  if (text !== undefined) made.textContent = text; // Text only, never markup.
  return made;
}

// Injective's explorer for each network, for a page with no agent read yet (a withdrawal before the
// first start). The agent read names the same pages.
const EXPLORER_TX = { testnet: "https://testnet.explorer.injective.network/transaction/", mainnet: "https://explorer.injective.network/transaction/" };

function explorerUrl(hash) {
  const base = (state.agent && state.agent.explorer_tx) || (state.config && EXPLORER_TX[state.config.network]);
  if (!base || typeof hash !== "string" || !/^[0-9A-Za-z]+$/.test(hash)) return null;
  try {
    const url = new URL(base + hash);
    return url.protocol === "https:" ? url.href : null;
  } catch {
    return null;
  }
}

// Whether an open position has its stop-loss: "placing" in the first moments after the entry,
// "missing" once that has passed (or for a position the agent did not open), else null.
function stopState(agent) {
  const position = agent && agent.position;
  if (!position || known(position.stop_price)) return null;
  const opened = known(position.opened_ms) ? Number(position.opened_ms) : null;
  return opened !== null && known(agent.now_ms) && Number(agent.now_ms) - opened < STOP_PLACING_MS ? "placing" : "missing";
}

// Why the newest run stopped, when it was not the owner's own Stop, in the agent's words. What to do
// about it is the bar above the page, with its button.
function stopWhy(agent) {
  const reason = agent && agent.stopped ? agent.stopped.reason : null;
  if (reason === "grant_lost") return "HaloTrade stopped me because my trading access ended.";
  if (reason === "balance_low") return `HaloTrade stopped me because the balance fell under ${state.config.min_deposit_usd} USDC.`;
  if (reason === "telegram") return "You stopped me from Telegram.";
  if (reason === "chat") return "You stopped me in the chat. Tell me to start again there.";
  return null;
}

// Stopped by the server for a balance under the minimum, and still under it: the fix is a deposit.
function fundsLow() {
  const { agent } = state;
  if (state.sessionLost || !agent || isRunning() || !agent.stopped || agent.stopped.reason !== "balance_low") return false;
  return state.equityRead && known(state.balance) && Number(state.balance) < Number(state.config.min_deposit_usd);
}

function statusParts() {
  const { agent } = state;
  if (state.sessionLost) return state.userStatus === "paused" ? [{ text: "Stopped." }] : [];
  if (agent === null) return [];
  const running = isRunning();
  if (agent.halted_by_operator === true) {
    return [{ text: running ? "Trading is paused by HaloTrade." : "Stopped. Trading is paused by HaloTrade." }];
  }
  const side = agent.position ? agent.position.side : null;
  const naked = stopState(agent) === "missing";
  if (!running) {
    const left = agent.position_unavailable ? "The position could not be read." : side ? `Your ${side} is still open${naked ? " with no stop-loss" : ""}.` : "No position open.";
    const at = agent.stopped && known(agent.stopped.at_ms) ? [{ text: `Stopped at ${decisionTime(Number(agent.stopped.at_ms))}.` }] : [];
    return [{ text: `Stopped. ${left}`, alarm: naked }, ...at];
  }
  const doing = { text: agent.position_unavailable ? "The position could not be read." : side ? `Holding ${side}${naked ? " with no stop-loss" : ""}.` : "Watching the market.", alarm: naked };
  const next = agent.next_run_ms;
  const late = next !== null && next !== undefined ? agent.now_ms - next : null;
  const delayed = late !== null && late > DELAYED_AFTER_MS;
  const when = late === null ? "" : late >= 0 ? "due now" : clockTime(next);
  if (agent.last_checked_ms === null || agent.last_checked_ms === undefined) {
    if (delayed) return [doing, { text: `Delayed, first check was due ${clockTime(next)}.`, alarm: true }];
    return when ? [doing, { text: `First check ${when}.` }] : [doing];
  }
  // A check that failed is not a check: it never reads as "Checked".
  const failed = agent.decisions[0] && agent.decisions[0].outcome === "no_decision";
  const past = `${failed ? "Could not check at" : "Checked"} ${clockTime(agent.last_checked_ms)}`;
  if (delayed) return [doing, { text: `${past}.`, alarm: failed }, { text: `Delayed, next was due ${clockTime(next)}.`, alarm: true }];
  return [doing, { text: when ? `${past}, next ${when}.` : `${past}.`, alarm: failed }];
}

// The status dot's colour says the state, not just "on": the green pulse only while the agent runs
// on data that is fresh. Paused by us is grey; data we could not refresh is gold; broken is red.
function statusTone(parts) {
  const { agent } = state;
  if (parts.some((part) => part.alarm) || (agent && agent.position_unavailable)) return "alarm";
  if (cannotTrade()) return "alarm";
  if (agent && agent.halted_by_operator === true) return "paused";
  // Stopped by the server, not the owner: gold, since something needs doing.
  if (!isRunning() && agent && agent.stopped && ["grant_lost", "balance_low"].includes(agent.stopped.reason)) return "stale";
  if (!isRunning()) return "idle";
  return state.agentReadFailed ? "stale" : "running";
}

function renderStatus() {
  const parts = statusParts();
  const status = $("agent-status");
  $("headline").dataset.tone = statusTone(parts);
  status.hidden = parts.length === 0;
  // Under the agent's own sentence, what it is doing is already said on screen: the line shows only
  // the times and the why. The first part stays for screen readers, which hear this line, not the sentence.
  const said = !state.sessionLost && state.agent !== null;
  const key = JSON.stringify([said, parts]);
  if (state.statusKey === key) return; // Rewritten only on a change, so a screen reader hears only that.
  state.statusKey = key;
  status.classList.toggle("is-said", said && parts.length === 1);
  status.replaceChildren(...parts.flatMap((part, index) => {
    const span = node("span", [part.alarm ? "alarm" : "", said && index === 0 ? "visually-hidden" : ""].filter(Boolean).join(" "), part.text);
    return index === 0 ? [span] : [" ", span];
  }));
}

// Nothing can trade, whatever the agent is doing: Injective has stopped making blocks, or the
// trading access the wallet signed has ended.
function chainHalted() {
  return state.chainStalledSince !== null && state.chainStalledSince !== undefined;
}
function cannotTrade() {
  return !state.sessionLost && state.agent !== null && (chainHalted() || Boolean(state.accessEnded));
}

// The side column's word for the agent's state, the same on every page: short, since the overview's
// sentence says the rest. Never a calm word while nothing can trade.
function sideStatus() {
  const { agent } = state;
  if (state.sessionLost) return state.userStatus === "paused" ? "Stopped" : "";
  if (agent === null) return "";
  if (agent.halted_by_operator === true) return "Paused by HaloTrade";
  if (chainHalted()) return "Injective halted";
  if (state.accessEnded) return "Can't trade, access ended";
  if (agent.position_unavailable) return "Could not read position";
  const side = agent.position ? agent.position.side : null;
  const naked = side && stopState(agent) === "missing" ? ", no stop-loss" : "";
  if (!isRunning()) return side ? `Stopped, ${side} open${naked}` : "Stopped";
  const trouble = checkTrouble(agent);
  if (!side && trouble) return trouble === "failed" ? "Check failed" : "Check late";
  return side ? `Holding ${side}${naked}` : "Watching";
}

// The line under the character's name in the chat panel: what the agent is doing, in the side
// column's words. Null before there is anything to say.
function agentDoing() {
  const doing = sideStatus();
  return doing === "Watching" ? "Watching the market" : doing || null;
}

// A running agent's last check: failed, or late past the delay the status line also counts.
function checkTrouble(agent) {
  if (!agent || !isRunning()) return null;
  if (agent.decisions && agent.decisions[0] && agent.decisions[0].outcome === "no_decision" && known(agent.last_checked_ms)) return "failed";
  const next = agent.next_run_ms;
  const late = next !== null && next !== undefined ? agent.now_ms - next : null;
  return late !== null && late > DELAYED_AFTER_MS ? "late" : null;
}

function groupDecisions(decisions) {
  const rows = [];
  for (const decision of decisions) {
    const last = rows[rows.length - 1];
    if (decision.outcome === "hold" && last && last.items[0].outcome === "hold") last.items.push(decision);
    else rows.push({ items: [decision] });
  }
  return rows;
}

// A check that traded nothing: its label already says so. Only a close that did not go through adds
// what that meant for the money, the trade still open.
const NO_TRADE = new Set(["no_decision", "rejected", "skipped"]);

function decisionLines(decision) {
  let plain = CODE_LINES[decision.code] || OUTCOME_LINES[decision.outcome];
  if (plain && NO_TRADE.has(decision.outcome)) {
    const closing = decision.snapshot && decision.snapshot.chose && decision.snapshot.chose.action === "close";
    if (closing) plain = `${plain} The position stays open.`;
  }
  const lines = [];
  if (plain) lines.push(node("p", "decision-reason", plain));
  if (decision.reason) lines.push(node("p", "decision-reason model", decision.reason));
  if (WAKE_LABELS[decision.trigger]) lines.push(node("p", "decision-wake", WAKE_LABELS[decision.trigger]));
  return lines;
}

function timeNode(ms, label = decisionTime(ms)) {
  const time = node("time", "", label);
  time.dateTime = new Date(ms).toISOString();
  return time;
}

function decisionHead(label, side, time, receipt = null, result = null) {
  const head = node("p", "decision-head");
  head.append(node("span", "decision-label", label));
  if (side) head.append(node("span", "decision-side", side));
  if (result) head.append(result);
  // Its seal: open while the record is saved here, closed in orange once Injective holds it. The
  // receipt inside says when, and checks it.
  const seal = receipt ? sealMark(receipt.hash, { locked: Boolean(receipt.sealed) }) : null;
  if (seal) {
    const words = receipt.sealed ? "Locked on Injective" : "Saved, not locked on Injective yet";
    const holder = node("span", receipt.sealed ? "decision-seal is-locked" : "decision-seal");
    holder.title = words;
    holder.append(seal, node("span", "visually-hidden", words));
    head.append(holder);
  }
  head.append(time);
  return head;
}

function disclosure(key, summaryNodes, bodyNodes) {
  const details = node("details");
  details.dataset.key = key;
  const summary = node("summary");
  summary.append(...summaryNodes);
  details.append(summary, ...bodyNodes);
  return details;
}

function rowKey(row) {
  const oldest = row.items[row.items.length - 1]; // A run of holds grows at its newest end.
  return `${oldest.outcome}:${oldest.created_ms}`;
}

// The decisions list, with each trade's end where no decision of the agent's ended it (a stop-loss,
// a take-profit, a close outside this site), so the list tells every trade from its start to its end.
// Ends older than the oldest decision shown are left out: their start is not in the list either.
function timelineRows(agent) {
  const decisions = agent.decisions.filter((decision) => decision.code !== "NO_CHANGE"); // "Last checked" already covers these.
  const oldest = decisions.length ? decisions[decisions.length - 1].created_ms : Infinity;
  const ends = agent.trades
    .filter((trade) => known(trade.closed_ms) && trade.closed_ms >= oldest && !decisionNear(decisions, "closed", trade.closed_ms, ENTRY_MATCH_MS))
    .map((trade) => ({ outcome: "exit", created_ms: trade.closed_ms, side: trade.side, trade }));
  return groupDecisions([...decisions, ...ends].sort((a, b) => b.created_ms - a.created_ms));
}

// The trade a close decision ended, for its result.
function tradeClosedNear(ms) {
  return ((state.agent && state.agent.trades) || []).find((trade) => known(trade.closed_ms) && Math.abs(trade.closed_ms - ms) <= ENTRY_MATCH_MS) || null;
}

function resultChip(trade) {
  if (!trade || !known(trade.pnl_usd)) return null;
  const tone = toneOf(trade.pnl_usd);
  return node("span", `decision-result${tone ? ` ${tone}` : ""}`, `≈ ${signedMoney(trade.pnl_usd)}`);
}

// A trade that ended without a decision: how, with what result, and its prices and length inside.
function exitRow(row) {
  const { trade } = row.items[0];
  const item = node("li", "decision");
  item.dataset.outcome = "exit";
  if (trade.side) item.dataset.side = trade.side;
  const tone = known(trade.pnl_usd) ? toneOf(trade.pnl_usd) : "";
  if (tone) item.dataset.result = tone;
  const side = trade.side === "short" ? "Short" : "Long";
  const size = known(trade.quantity) ? ` ${quantity(trade.quantity)} ${asset()}` : "";
  const prices = known(trade.entry_price) && known(trade.exit_price) ? ` from ${price(trade.entry_price)} to ${price(trade.exit_price)}` : "";
  const line = node("p", "decision-reason", `${side}${size}${prices}, held ${duration(trade.closed_ms - trade.opened_ms)}.`);
  const facts = node("dl", "facts why-facts");
  const add = (label, ...content) => {
    const value = node("dd");
    value.append(...content);
    facts.append(node("dt", "", label), value);
  };
  add("Result", known(trade.pnl_usd) ? `≈ ${signedMoney(trade.pnl_usd)} after fees` : "Unavailable");
  add("Opened", decisionTime(trade.opened_ms));
  const url = explorerUrl(trade.tx_hash);
  if (url) {
    const link = node("a", "", "View on Injective");
    link.href = url;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    add("Transaction", link);
  }
  const box = node("div", "decision-why");
  box.append(facts);
  item.append(disclosure(rowKey(row), [decisionHead(closeReasonLine(trade), trade.side, timeNode(trade.closed_ms), null, resultChip(trade)), line], [box]));
  return item;
}

function decisionRow(row) {
  const first = row.items[0];
  if (first.outcome === "exit") return exitRow(row);
  const item = node("li", "decision");
  item.dataset.outcome = first.outcome;
  if (first.side) item.dataset.side = first.side;
  const label = OUTCOME_LABELS[first.outcome] || "Decision";
  if (row.items.length > 1) {
    const oldest = row.items[row.items.length - 1];
    const range = timeRange(oldest.created_ms, first.created_ms);
    // One way of writing the times down the list, so they line up: the clock alone when the run
    // stays within one day (the range above names it), the day and clock when it crosses midnight.
    const oneDay = sameDay(oldest.created_ms, first.created_ms);
    const held = node("ol", oneDay ? "decision-held" : "decision-held is-dated");
    held.append(...row.items.map((decision) => {
      const entry = node("li");
      const at = oneDay ? clockTime(decision.created_ms) : `${shortDate(decision.created_ms)} ${clockTime(decision.created_ms)}`;
      const line = [timeNode(decision.created_ms, at), node("p", "", decision.reason || "No reason given.")];
      if (decision.snapshot) entry.append(disclosure(`held:${decision.created_ms}`, line, [why(decision)]));
      else entry.append(...line);
      return entry;
    }));
    item.append(disclosure(rowKey(row), [decisionHead(`${label} ×${row.items.length}`, first.side, timeNode(first.created_ms, range)), ...decisionLines(first)], [held]));
    return item;
  }
  // A close says what the trade made, as the chart's exit dot does.
  const ended = first.outcome === "closed" ? tradeClosedNear(first.created_ms) : null;
  if (ended && known(ended.pnl_usd) && toneOf(ended.pnl_usd)) item.dataset.result = toneOf(ended.pnl_usd);
  const summary = [decisionHead(label, first.side, timeNode(first.created_ms), first.receipt || null, resultChip(ended)), ...decisionLines(first)];
  if (first.code || first.snapshot) item.append(disclosure(rowKey(row), summary, [why(first)]));
  else item.append(...summary);
  return item;
}

function renderDecisions(agent) {
  const list = $("decisions-list");
  const rows = timelineRows(agent);
  const shown = Math.min(state.decisionRows, rows.length);
  $("decisions-empty").hidden = rows.length > 0;
  if (!rows.length) setText($("decisions-empty"), emptyDecisions(agent, "Each check of the market shows here, with its reason."));
  $("decisions-more").hidden = shown >= rows.length;
  // A receipt's line depends on whether the agent runs; a close's result on the trades.
  const key = JSON.stringify([rows.slice(0, shown).map((row) => row.items), agent.trades, shown, isRunning()]);
  if (state.decisionsKey === key) return; // Rebuilt only on a change, so a poll keeps any selection.
  state.decisionsKey = key;
  const open = new Set([...list.querySelectorAll("details[open]")].map((details) => details.dataset.key));
  list.replaceChildren(...rows.slice(0, shown).map(decisionRow));
  list.querySelectorAll("details").forEach((details) => {
    details.open = open.has(details.dataset.key);
  });
}

function closeReasonLine(trade) {
  switch (trade.close_reason) {
    case "stop": return "Stop-loss";
    case "take_profit": return "Take-profit";
    case "stop_trigger_failed": return "Stop-loss (we closed it)";
    case "flatten": return "Closed by us, it had no stop-loss";
    case "external": return "Closed outside this site";
    case "close":
      if (trade.closed_by === "owner") return "Closed by you";
      return trade.closed_by === "agent" ? "Closed by the agent" : "Closed";
    default: return "Closed";
  }
}

function duration(ms) {
  const minutes = Math.round(Math.max(0, ms) / 60000);
  if (minutes < 1) return "under 1m";
  const hours = Math.floor(minutes / 60);
  if (hours === 0) return `${minutes}m`;
  return minutes % 60 === 0 ? `${hours}h` : `${hours}h ${minutes % 60}m`;
}

function tradeRow(trade) {
  const item = node("li", "trade");
  item.dataset.key = tradeKey(trade);
  const side = trade.side === "long" ? "Long" : trade.side === "short" ? "Short" : trade.side;
  const hasResult = known(trade.pnl_usd);
  // Worked out from the change in equity, so a deposit during the trade moves it: never exact.
  const tone = hasResult ? toneOf(trade.pnl_usd) : "";
  const result = node("span", `trade-result${tone ? ` ${tone}` : ""}`, hasResult ? `≈ ${signedMoney(trade.pnl_usd)}` : "Result unavailable");
  const details = node("details", "trade-details");
  const summary = node("summary", "trade-preview");
  const direction = node("span", "trade-side", side);
  if (["long", "short"].includes(trade.side)) direction.dataset.side = trade.side;
  summary.append(direction, node("span", "trade-reason", closeReasonLine(trade)), result);
  const meta = node("div", "trade-meta");
  meta.append(timeNode(trade.closed_ms));
  if (known(trade.quantity)) meta.append(node("span", "", `${side} ${quantity(trade.quantity)} ${asset()}`));
  meta.append(node("span", "trade-held", `Held ${duration(trade.closed_ms - trade.opened_ms)}`));
  const entry = known(trade.entry_price) ? price(trade.entry_price) : "entry unavailable";
  const exit = known(trade.exit_price) ? `≈ ${price(trade.exit_price)}` : "exit unavailable";
  meta.append(node("span", "trade-path", `Entry → exit  ${entry} → ${exit}`));
  const chart = node("a", "trade-open", "Show on chart");
  chart.href = "#chart";
  meta.append(chart);
  const url = explorerUrl(trade.tx_hash);
  if (url) {
    const link = node("a", "trade-link", "View on Injective ↗");
    link.href = url;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    link.setAttribute("aria-label", "View on Injective");
    meta.append(link);
  }
  details.append(summary, meta);
  item.append(details);
  return item;
}

function renderTrades(trades) {
  $("trades-empty").hidden = trades.length > 0;
  const wins = trades.filter((trade) => known(trade.pnl_usd) && centsSign(trade.pnl_usd) > 0).length;
  setText($("trades-count"), "");
  // The four numbers over the list. Results are worked out from equity, so the sum is approximate too.
  $("trades-stats").hidden = trades.length === 0;
  $("trade-totals").hidden = trades.length === 0;
  if (trades.length) {
    const results = trades.filter((trade) => known(trade.pnl_usd)).map((trade) => Number(trade.pnl_usd));
    const net = results.reduce((sum, value) => sum + value, 0);
    const held = trades.reduce((sum, trade) => sum + (trade.closed_ms - trade.opened_ms), 0) / trades.length;
    setText($("trades-total"), String(trades.length));
    setText($("trades-winrate"), winRate(wins, trades.length, wins / trades.length));
    setFigure($("trades-net"), results.length ? `≈ ${signedMoney(net)}` : "Unavailable");
    $("trades-net").classList.toggle("gain", results.length > 0 && centsSign(net) > 0);
    $("trades-net").classList.toggle("loss", results.length > 0 && centsSign(net) < 0);
    setText($("trades-hold"), duration(held));
  }
  const key = JSON.stringify(trades);
  if (state.tradesKey === key) return;
  state.tradesKey = key;
  const list = $("trades-list");
  const expanded = new Set([...list.querySelectorAll("details[open]")].map((el) => el.parentElement.dataset.key));
  list.replaceChildren(...trades.map((trade) => {
    const row = tradeRow(trade);
    row.firstElementChild.open = expanded.has(row.dataset.key);
    return row;
  }));
}

// The normal step states remain the source of truth. On a phone, only the first
// unfinished step is expanded. Wallet details and recovery actions stay reachable.
function renderGuidedSetup() {
  const layout = $("layout");
  const steps = [...$("steps").children];
  const current = steps.find((step) => ["active", "blocked"].includes(step.dataset.state));
  const guided = state.verified && !state.demo && !state.revoked && !state.chainRevokeOffer && !hasStarted() && Boolean(current);
  layout.classList.toggle("guided", guided);
  const previous = $("steps").querySelector(".current-step");
  const follow = guided && previous && previous !== current && previous.contains(document.activeElement) &&
    window.matchMedia("(max-width: 40rem)").matches;
  for (const step of steps) step.classList.toggle("current-step", guided && step === current);
  if (follow) {
    const heading = current.querySelector("h2");
    heading.tabIndex = -1;
    heading.focus();
  }
  if (!guided) return;
  const gap = Math.max(0, Number(state.config.min_deposit_usd) - state.balance);
  const needFunds = current === stepEl("deposit") && state.config.network === "testnet" &&
    state.equityRead && state.walletUsdc !== null && state.walletUsdc < gap;
  layout.classList.toggle("needs-test-funds", needFunds);
  layout.classList.toggle("excess-funds", current.dataset.state === "blocked" || state.overLimit);
  $("funding-gap").hidden = !needFunds;
  if (needFunds) setText($("funding-gap"), `You'll need ${formatUsdc(gap - state.walletUsdc)} more in your wallet.`);
  const incoming = state.incoming;
  const loaded = incoming?.preset && !incoming.retired_ms && incoming.preset === chosenPreset() &&
    stable(incomingTuning()) === stable(chosenTuning());
  layout.classList.toggle("with-draft", Boolean(loaded));
  $("guided-review").hidden = !loaded;
  $("guided-source").hidden = !loaded || current === stepEl("strategy");
  if (loaded) setText($("guided-source"), incoming.name);
  if (loaded) {
    const changes = [...$("apply-changes").children].map((chip) => chip.textContent);
    setText($("guided-review"), [incoming.name, ...changes].join(" · "));
  }
  const name = ["Wallet", "Funds", "Permission", "Strategy"][steps.indexOf(current)];
  setText($("setup-progress"), `Step ${steps.indexOf(current) + 1} of ${steps.length} · ${name}`);
}

function renderSetup(dashboard) {
  const needsYou = state.verified && ["connect", "deposit", "grant"].some((name) => ["active", "blocked"].includes(stepEl(name).dataset.state));
  const open = !dashboard || (state.setupOpen === null ? needsYou : state.setupOpen);
  if (dashboard && needsYou && !state.viewPicked && !state.viewAuto) {
    state.view = "account";
    state.viewAuto = true;
  }
  $("views-account-flag").hidden = !(dashboard && needsYou);
  state.accessEnded = dashboard && ["active", "blocked"].includes(stepEl("grant").dataset.state);
  $("layout").classList.toggle("dashboard", dashboard);
  // Which page shows: the side column leaves out what that page already says (CSS).
  $("layout").dataset.view = dashboard ? state.view : "";
  $("setup-toggle").hidden = !dashboard;
  $("setup-toggle").setAttribute("aria-expanded", String(open));
  setText($("setup-toggle-state"), open ? "Hide" : "Show");
  $("steps").hidden = !open;
}

// Each page is shown alone on the dashboard. Without a dashboard only the setup and account cards
// show; without a session only the overview, where "Sign in again" is.
function renderViews(dashboard, lost = false) {
  const pages = dashboard && !lost;
  $("views").hidden = !pages;
  document.body.classList.toggle("has-views", pages);
  const shown = !dashboard ? "account" : lost ? "overview" : state.view;
  document.querySelectorAll(".view").forEach((view) => {
    view.hidden = view.dataset.view !== shown;
  });
  document.querySelectorAll("#views a[data-view]").forEach((link) => {
    if (link.dataset.view === state.view) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  });
}

function showView(name) {
  if (!VIEWS.includes(name)) return;
  state.view = name;
  state.viewPicked = true;
  if (window.location.hash !== `#${name}`) window.history.pushState(null, "", `#${name}`);
}

// "All decisions": the Chart page, scrolled to the list where it sits under the chart (a phone).
function openDecisions(event) {
  event.preventDefault();
  showView("chart");
  render();
  window.scrollTo(0, 0);
  $("chart-history").open = true;
  $("agent-decisions").scrollIntoView({ block: "nearest" });
}

function onViewChange() {
  const name = viewFromHash() || VIEWS[0];
  if (name !== "chart" && state.chartExpanded) setExpanded(false);
  if (name === state.view && state.viewPicked) return;
  showView(name);
  render();
  window.scrollTo(0, 0);
}

function toggleSetup() {
  state.setupOpen = $("setup-toggle").getAttribute("aria-expanded") !== "true";
  render();
}

// From the access alarm: the Account page, setup open, at the grant step.
function openGrant() {
  showView("account");
  state.setupOpen = true;
  render();
  stepEl("grant").scrollIntoView({ block: "center" });
  const allow = stepEl("grant").querySelector("button.primary:not([hidden])");
  if (allow) allow.focus({ preventScroll: true });
}

// From the balance bar: the Account page, setup open, the deposit form open at its amount.
function openDeposit() {
  showView("account");
  state.setupOpen = true;
  const step = stepEl("deposit");
  step.classList.add("open");
  render();
  step.scrollIntoView({ block: "center" });
  $("amount-input").focus({ preventScroll: true });
}

// The strategy choice and the caution live in step 4, so a restart goes through them too.
function openStart() {
  showView("account");
  state.setupOpen = true;
  render();
  (document.querySelector("input[name='preset']:checked") || document.querySelector("input[name='preset']")).focus();
}

const STOP_WORDS = { 1.5: "Tight", 2: "Medium", 3: "Wide" };

// "Risks about 1.50 USDC a trade to make about 2.00": the loss limit per trade on this balance, and
// the target's distance over the stop's. Before a deposit, the same as a ratio.
function renderPresetOdds() {
  document.querySelectorAll(".preset-odds").forEach((line) => {
    const preset = (state.config.presets || []).find((entry) => entry.id === line.dataset.preset);
    const usual = preset && preset.tuning && preset.tuning.defaults;
    const set = (preset && state.tuning[preset.id]) || usual;
    if (!set || !known(set.stop_atr)) {
      line.hidden = true;
      return;
    }
    const ratio = known(set.take_profit_atr) ? Number(set.take_profit_atr) / Number(set.stop_atr) : null;
    const risk = state.equityRead && Number(state.balance) > 0 && set.risk && known(set.risk.per_trade) ? Number(state.balance) * Number(set.risk.per_trade) : null;
    line.hidden = risk === null && ratio === null;
    if (line.hidden) return;
    if (risk === null) line.textContent = `Aims to make about ${Number(ratio.toFixed(1))}× what it risks on a trade.`;
    else line.textContent = ratio === null ? `Risks about ${money(risk)} a trade.` : `Risks about ${money(risk)} a trade to make about ${money(risk * ratio)}.`;
  });
}

function renderPlan() {
  renderPresetOdds();
  const { config } = state;
  const plan = config.plan || {};
  const preset = (config.presets || []).find((entry) => entry.id === chosenPreset());
  // With a preset chosen these are the settings it would start with. Before that, the server's own.
  const tuning = chosenTuning();
  const every = tuning ? tuning.interval_s : plan.decision_interval_s;
  const stop = tuning ? tuning.stop_atr : preset && preset.stop_atr;
  const risk = tuning ? tuning.risk : { per_trade: plan.risk_per_trade, daily_loss: plan.daily_loss };
  const ofBalance = (rate) => (state.equityRead && known(rate) ? `about ${money(state.balance * Number(rate))}` : "Unavailable");
  setFact("plan-checks", known(every) ? everyLabel(Number(every)) : "Unavailable");
  setFact("plan-stop", known(stop) ? `${STOP_WORDS[stop] || "Set"}, ${stop}× hourly move` : null);
  setFact("plan-loss", ofBalance(risk.per_trade));
  setFact("plan-limit", ofBalance(risk.daily_loss));
  const spec = tuningSpec();
  drawFlow($("setup-flow-list"), {
    ticker: config.market && config.market.ticker,
    preset: preset || null,
    tuning: tuning || null,
    options: spec ? spec.options : null,
    plan,
    balance: state.equityRead ? state.balance : null,
  });
}

// "How each check works": the same steps before starting, with what is chosen, and on the dashboard,
// with what the agent runs. Drawn again only when a value in them changes.
function drawFlow(list, input) {
  const steps = flowSteps(input);
  const key = JSON.stringify(steps);
  if (list.dataset.key === key) return;
  list.dataset.key = key;
  list.replaceChildren(...steps.map((step) => {
    const item = node("li", "flow-step");
    item.dataset.who = step.who;
    const head = node("div", "flow-head");
    const who = node("span", "flow-who");
    who.append(node("span", "visually-hidden", "Kept by "), WHO[step.who]);
    head.append(node("p", "flow-title", step.title), who);
    const lines = node("ul", "flow-lines");
    lines.append(...step.lines.map((line) => node("li", "", line)));
    item.append(head, lines);
    return item;
  }));
}

function renderDashFlow(agent) {
  const fold = $("dash-flow");
  const preset = agent && agent.preset ? (state.config.presets || []).find((entry) => entry.id === agent.preset) : null;
  fold.hidden = !preset;
  if (!preset) return;
  drawFlow($("dash-flow-list"), {
    ticker: state.config.market && state.config.market.ticker,
    preset,
    tuning: agent.tuning || (preset.tuning && preset.tuning.defaults) || null,
    options: preset.tuning ? preset.tuning.options : null,
    plan: state.config.plan || {},
    balance: state.equityRead ? state.balance : null,
  });
}

// The settings editor: one short menu per value. `tune.js` decides the rows; this draws them.
const tuneId = (id) => `tune-${id.replace(".", "-")}`;

function choiceLocked() {
  const first = document.querySelector("input[name='preset']");
  return Boolean(first && first.disabled);
}

function lockTune(locked) {
  document.querySelectorAll("#tune-fields select").forEach((select) => {
    select.disabled = locked || select.dataset.fixed === "true";
  });
  $("tune-reset").disabled = locked;
}

const TUNE_TERMS = { stop_atr: "def-hourly", take_profit_atr: "def-hourly", extend_target: "def-longer", "risk.leverage": "def-leverage", "checks.funding": "def-funding" };

function tuneRow(field, locked) {
  const row = node("div", "tune-row");
  row.dataset.changed = String(field.changed);
  const term = TUNE_TERMS[field.id];
  const label = node("label", term ? "visually-hidden" : "", field.label);
  label.htmlFor = tuneId(field.id);
  const select = document.createElement("select");
  select.id = tuneId(field.id);
  select.dataset.field = field.id;
  if (field.fixed) select.dataset.fixed = "true";
  field.options.forEach((choice) => {
    const option = node("option", "", choice.label);
    option.value = choice.value;
    option.disabled = Boolean(choice.disabled);
    select.append(option);
  });
  select.value = field.value;
  select.disabled = locked || Boolean(field.fixed);
  const name = node("div", "tune-name");
  const dot = node("span", "tune-dot");
  dot.setAttribute("aria-hidden", "true");
  if (term) {
    const word = node("button", "term tune-term", field.label);
    word.type = "button";
    word.setAttribute("popovertarget", term);
    name.append(label, word, dot);
  } else {
    name.append(label, dot);
  }
  row.append(name, select);
  return row;
}

function renderTune() {
  const spec = tuningSpec();
  $("tune").hidden = !spec;
  if (!spec) {
    state.tuneKey = "";
    return;
  }
  const tuning = chosenTuning();
  const changed = edited(spec, tuning);
  $("tune-mark").hidden = !changed;
  $("tune-reset").hidden = !changed;
  const key = `${chosenPreset()}:${stable(tuning)}`;
  if (key === state.tuneKey) return; // a redraw would close an open menu
  state.tuneKey = key;
  const locked = choiceLocked();
  const groups = new Map();
  for (const field of fieldsFor(spec, tuning, { balance: state.equityRead ? state.balance : null })) {
    if (!groups.has(field.group)) {
      const group = node("div", "tune-group");
      const title = node("p", "tune-group-title", GROUPS[field.group]);
      title.id = `tune-group-${field.group}`;
      group.setAttribute("role", "group");
      group.setAttribute("aria-labelledby", title.id);
      group.append(title);
      groups.set(field.group, group);
    }
    groups.get(field.group).append(tuneRow(field, locked));
  }
  $("tune-fields").replaceChildren(...groups.values());
}

function onTune(event) {
  const select = event.target.closest("select[data-field]");
  const spec = tuningSpec();
  if (!select || !spec) return;
  const id = select.dataset.field;
  state.tuning[chosenPreset()] = applyChoice(spec, chosenTuning(), id, select.value);
  state.tuneKey = ""; // draw again even when nothing changed, so the menu shows what is in force
  syncStart();
  const again = document.getElementById(tuneId(id));
  if (again) again.focus();
}

function resetTune() {
  const spec = tuningSpec();
  if (!spec) return;
  state.tuning[chosenPreset()] = sanitize(spec, null);
  syncStart();
  $("tune").querySelector("summary").focus();
}

// A wallet that last ran with its own settings finds them in the editor again.
function seedTuning() {
  const { agent } = state;
  if (!agent || !agent.preset || !agent.tuning || Object.hasOwn(state.tuning, agent.preset)) return;
  const spec = tuningSpec(agent.preset);
  if (spec) state.tuning[agent.preset] = sanitize(spec, agent.tuning);
}

/** The published strategy's name when the settings are one; else "Trend", or "Trend, edited". */
function strategyLabel(agent) {
  if (agent.shared && agent.shared.name) return agent.shared.name;
  return agent.custom ? `${presetName(agent.preset)}, edited` : presetName(agent.preset);
}

// The Strategy figure links to the published strategy's page when the agent runs one.
function renderStrategyFact(agent) {
  setFact("agent-preset", strategyLabel(agent));
  const shared = agent.shared;
  if (!shared || typeof shared.path !== "string" || !shared.path.startsWith("/strategies/")) return;
  const anchor = node("a", "agent-strategy-link", shared.name);
  anchor.href = shared.path;
  $("agent-preset").replaceChildren(anchor);
}

// The line the wallet signed, one choice per row.
function renderSettings(line) {
  const text = typeof line === "string" ? line : "";
  $("agent-settings").hidden = !text || state.revoked; // a revoked wallet has no agent to set
  if (text === state.settingsKey) return;
  state.settingsKey = text;
  const shown = (part) => part.replace(/(\d)x\b/g, "$1\u00d7").replace(/ percent\b/g, "%");
  const rows = text.split("; ").filter(Boolean).map((part) => node("li", "", shown(part[0].toUpperCase() + part.slice(1))));
  $("agent-settings-list").replaceChildren(...rows);
}

function signedPct(value) {
  const number = Number(value);
  return `${number < 0 ? "−" : "+"}${Math.abs(number).toFixed(2)}%`;
}

function asset() {
  return state.config.market.ticker.split("/")[0];
}

function seenParts(seen) {
  const parts = [];
  if (known(seen.mark)) parts.push(`Price ${price(seen.mark)}`);
  if (seen.trend) parts.push(`Trend ${seen.trend}`);
  if (known(seen.atr_pct)) parts.push(`Usual hourly move ${Number(seen.atr_pct).toFixed(2)}%`);
  if (known(seen.ret_1h_pct)) parts.push(`1h ${signedPct(seen.ret_1h_pct)}`);
  if (known(seen.ret_4h_pct)) parts.push(`4h ${signedPct(seen.ret_4h_pct)}`);
  if (known(seen.ret_24h_pct)) parts.push(`24h ${signedPct(seen.ret_24h_pct)}`);
  if (known(seen.volatility)) parts.push(`Volatility ${Number(seen.volatility).toFixed(2)}× normal`);
  if (known(seen.funding_bps)) parts.push(`Funding fee ${pctOfBps(seen.funding_bps)}`);
  return parts;
}

function chips(parts) {
  const row = node("span", "chips");
  parts.forEach((part, index) => {
    if (index) row.append(" ");
    row.append(node("span", "chip", part));
  });
  return row;
}

function checkRow(check) {
  const known_ = CHECK_LABELS[check.id];
  if (!known_) return null;
  const item = node("li", "check");
  item.dataset.ok = check.ok === null || check.ok === undefined ? "unknown" : String(check.ok);
  item.append(node("span", "check-name", known_.label));
  const value = check.value === null || check.value === undefined ? null : known_.value(check.value);
  item.append(node("span", "check-value", value || (check.ok === null || check.ok === undefined ? "Unknown" : "")));
  return item;
}

function checkList(setup) {
  const list = node("ul", "checks");
  list.append(...(setup.checks || []).map(checkRow).filter(Boolean));
  return list;
}

function choseLine(chose) {
  if (chose.action === "hold") return "Hold";
  if (chose.action === "close") return "Close the position";
  const side = chose.side === "short" ? "Short" : "Long";
  const target = known(chose.take_profit_atr) ? `take-profit ${chose.take_profit_atr}× hourly move` : "no take-profit";
  return `Stop-loss ${chose.stop_atr}× hourly move, ${target}`;
}

function serverLine(server) {
  const parts = [];
  if (known(server.quantity)) parts.push(`Size ${quantity(server.quantity)} ${asset()}`);
  if (known(server.entry_price)) parts.push(`entered at ${price(server.entry_price)}`);
  if (known(server.stop_price)) parts.push(`stop-loss ${price(server.stop_price)}`);
  if (known(server.take_profit_price)) parts.push(`take-profit ${price(server.take_profit_price)}`);
  if (known(server.worst_loss_usd)) parts.push(`max loss about ${signedMoney(-Number(server.worst_loss_usd))}`);
  if (server.exit_rule) parts.push("closed by the strategy's exit rule");
  const line = parts.join(", ");
  return line ? line[0].toUpperCase() + line.slice(1) : "";
}

function bps(value) {
  return `${Number(value) < 0 ? "\u2212" : "+"}${pctOfBps(Math.abs(Number(value)))}`;
}

// Basis points as a percent a beginner can read: 0.5 bps is 0.005%.
function pctOfBps(value) {
  return `${Number((Number(value) / 100).toPrecision(2))}%`;
}

function marketParts(market) {
  const parts = [];
  if (BIAS_LABELS[market.bias]) parts.push(BIAS_LABELS[market.bias]);
  if (EVENT_RISK_LABELS[market.event_risk]) parts.push(`News risk ${EVENT_RISK_LABELS[market.event_risk].toLowerCase()}`);
  if (known(market.funding_avg_bps)) parts.push(`Funding fee ${bps(market.funding_avg_bps)}`);
  if (known(market.fear_greed)) parts.push(`Fear and Greed ${Number(market.fear_greed)}`);
  return parts;
}

// A past trade the AI was reminded of: its side and result in USDC (an older record without the
// amount says only whether it won).
function recalledLine(recalled) {
  const row = node("span", "decision-recall");
  const usd = known(recalled.pnl_usd);
  const loss = Number(usd ? recalled.pnl_usd : recalled.r) < 0;
  const side = recalled.side === "short" ? "Short" : "Long";
  row.append(`${side}, `);
  row.append(node("span", loss ? "loss" : "", usd ? signedMoney(recalled.pnl_usd) : loss ? "lost" : "won"));
  const reasons = (recalled.matched || []).map((key) => MATCH_LABELS[key]).filter(Boolean);
  if (reasons.length) row.append(`. Same ${reasons.join(", ")}`);
  return row;
}

// What a decision was, in plain words first; what the AI looked at and the codes for support are
// folded under "More details".
function why(decision) {
  const { snapshot: snap } = decision;
  const box = node("div", "decision-why");
  const facts = node("dl", "facts why-facts");
  const more = node("dl", "facts why-facts");
  const adder = (list) => (label, ...content) => {
    const value = node("dd");
    value.append(...content);
    list.append(node("dt", "", label), value);
  };
  const add = adder(facts);
  const addMore = adder(more);
  if (snap && snap.setup && (snap.setup.checks || []).length) add("Rules", checkList(snap.setup));
  if (decision.reason) add("Reason", decision.reason);
  if (snap && snap.counter) add("Would be wrong if", snap.counter);
  if (snap && snap.chose) add("Plan", choseLine(snap.chose));
  const server = snap && snap.server ? snap.server : {};
  const set = serverLine(server);
  if (set) add("Order", set);
  const links = (server.tx_hashes || []).map(explorerUrl).filter(Boolean).map((url) => {
    const link = node("a", "", "View on Injective");
    link.href = url;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    return link;
  });
  if (links.length) add("Transaction", ...links);

  addMore("What it saw", snap && snap.seen ? chips(seenParts(snap.seen)) : "Not recorded");
  const looked = (snap && snap.looked ? snap.looked : []).map((tool) => TOOL_LABELS[tool]).filter(Boolean);
  if (looked.length) addMore("Looked at", chips(looked));
  const market = snap && snap.market ? marketParts(snap.market) : [];
  if (market.length) addMore("Market at the time", chips(market));
  if (snap && snap.recalled && snap.recalled.length) addMore("Similar past trades", ...snap.recalled.map(recalledLine));
  if (server.limit) addMore("Limit", node("code", "", server.limit));
  if (decision.code) addMore("Code for support", node("code", "", decision.code));

  if (facts.childElementCount) box.append(facts);
  const folded = node("details", "why-more");
  folded.append(node("summary", "", "More details"), more);
  box.append(folded);
  if (decision.receipt) {
    const sealed = node("dl", "facts why-facts");
    adder(sealed)("Proof", receiptBox(decision.receipt));
    box.append(sealed);
  }
  return box;
}

const RECEIPT_PAGE = 400; // records in one read; the server takes up to 500

// A decision's receipt, for someone who has never heard of a hash: one line saying whether it is
// locked, a button to check it, and the technical parts folded away under "Details".
function receiptBox(receipt) {
  const box = node("div", "receipt");
  const locked = Boolean(receipt.sealed);
  const status = node(
    "p",
    locked ? "receipt-status is-locked" : "receipt-status",
    locked
      ? `Locked on Injective at ${decisionTime(receipt.sealed.at_ms)}.`
      : isRunning()
        ? `Saved at ${decisionTime(receipt.fixed_ms)}. It locks on Injective with the next order.`
        : `Saved at ${decisionTime(receipt.fixed_ms)}. It locks on Injective when the agent trades again.`,
  );
  const mark = sealMark(receipt.hash, { locked, size: "md" });
  if (mark) status.prepend(mark);
  const check = node("button", "receipt-check", "Check");
  check.type = "button";
  const head = node("div", "receipt-head");
  head.append(status, check);

  const result = node("div", "receipt-result");
  result.setAttribute("role", "status");

  const details = node("details", "receipt-more");
  const about = node("p", "", "Before each order, a fingerprint of this decision goes onto Injective. Change one letter of the decision and the fingerprint no longer matches, so Check would show it.");
  const facts = node("dl", "receipt-facts");
  const fingerprint = node("code", "receipt-hash", receipt.hash);
  facts.append(node("dt", "", "Fingerprint"), node("dd"));
  facts.lastChild.append(fingerprint);
  const url = locked ? explorerUrl(receipt.sealed.tx_hash) : null;
  if (url) {
    const link = node("a", "", "View on Injective");
    link.href = url;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    facts.append(node("dt", "", "Transaction"), node("dd"));
    facts.lastChild.append(link);
  }
  // The saved record itself, once a check has read it: last in the same fold, for whoever wants it.
  const record = node("div", "receipt-record");
  record.hidden = true;
  details.append(node("summary", "", "How to check this yourself"), about, facts, record);

  check.addEventListener("click", () => checkReceiptHere(receipt, { check, result, record }));
  // A record read while the fold was shut is measured again once it opens.
  details.addEventListener("toggle", () => {
    const pre = record.querySelector("pre");
    if (details.open && pre) markCut(pre);
  });
  box.append(head, result, details);
  return box;
}

async function checkReceiptHere(receipt, { check, result, record }) {
  check.disabled = true;
  result.replaceChildren(node("p", "", "Checking…"));
  const answer = await checkReceipt(receipt, {
    // A long run of holds can put many records between a decision and the order that locks it.
    readChain: async (from, to) => {
      const rows = [];
      for (let start = from; start <= to; start += RECEIPT_PAGE) {
        const page = await api.receipts(state.eth, state.session, start, Math.min(to, start + RECEIPT_PAGE - 1));
        rows.push(...page.receipts);
      }
      return rows;
    },
    readTx: txReader({ explorer: state.agent && state.agent.explorer_api, rest: state.rest }),
  });
  check.disabled = false;
  let match = null;
  if (answer.state === "sealed") {
    const view = sealView(answer);
    match = view.match;
    result.replaceChildren(view.seal);
  } else if (answer.state === "fixed") {
    result.replaceChildren(node("p", "receipt-ok", "Not changed so far. It is not locked on Injective yet."));
  } else if (answer.state === "broken") {
    result.replaceChildren(node("p", "receipt-bad", answer.headline), node("p", "receipt-why", answer.detail));
  } else {
    result.replaceChildren(node("p", "", answer.headline));
  }
  record.hidden = !answer.record;
  if (answer.record) {
    const text = JSON.stringify(answer.record, null, 2);
    const pre = node("pre", "", text);
    pre.tabIndex = 0; // it scrolls: the keyboard can reach it
    const head = node("div", "receipt-record-head");
    head.append(node("p", "receipt-label", "The saved record"));
    if (navigator.clipboard) {
      const copy = node("button", "inline receipt-copy", "Copy record");
      copy.type = "button";
      copy.addEventListener("click", async () => {
        try {
          await navigator.clipboard.writeText(text);
          setText(copy, "Copied");
        } catch {
          setText(copy, "Could not copy");
        }
      });
      head.append(copy);
    }
    record.replaceChildren(head, ...(match ? [match] : []), pre);
    pre.addEventListener("scroll", () => markCut(pre), { passive: true });
    requestAnimationFrame(() => markCut(pre));
  }
}

// The saved record fades at its foot while there is more below, and clears once scrolled to the end.
function markCut(pre) {
  pre.classList.toggle("is-cut", pre.scrollTop + pre.clientHeight < pre.scrollHeight - 4);
}

// A fingerprint shortened to its two ends, marked, with the whole of it on hover.
function printed(hash) {
  const code = node("code");
  code.title = hash;
  if (typeof hash !== "string" || hash.length < 16) {
    code.textContent = String(hash);
    return code;
  }
  code.append(node("b", "", hash.slice(0, 6)), "\u2026", node("b", "", hash.slice(-6)));
  return code;
}

// What a passed check found: two seals and one line on screen. The two fingerprints, worked out here
// and held on Injective (the same one, or reached through newer records), go in the saved-record fold.
function sealView(answer) {
  const seal = node("div", "receipt-seal");
  // Drawn from each fingerprint on its own: the same record gives the same ring, so the eye can
  // match them. Through newer records Injective holds another record's fingerprint, so one ring.
  const rings = node("div", "receipt-rings");
  const ring = (hash, label, computed = false) => {
    const mark = sealMark(hash, { locked: true, size: "lg", computed });
    if (!mark) return;
    const figure = node("figure", "receipt-ring");
    figure.append(mark, node("figcaption", "", label));
    rings.append(figure);
  };
  ring(answer.mine, "Your browser", true);
  if (!(answer.later > 0)) ring(answer.held, "Injective");
  if (rings.childElementCount) seal.append(rings);
  seal.append(node("p", "receipt-ok", `Not changed since it was saved. Checked ${clockTime(Date.now())}.`));
  const match = node("dl", "receipt-match");
  const add = (label, ...content) => {
    const value = node("dd");
    value.append(...content);
    match.append(node("dt", "", label), value);
  };
  add("Worked out in your browser", printed(answer.mine));
  if (answer.later > 0) {
    add("Locked on Injective", printed(answer.held), ` (through ${answer.later} newer ${answer.later === 1 ? "entry" : "entries"})`);
  } else {
    add("Locked on Injective", printed(answer.held), " (the same)");
  }
  return { seal, match };
}

function renderChart(perf) {
  const holder = $("equity-chart");
  const caption = $("equity-caption");
  // Nothing has moved yet (no trade, the value where it started): a flat line says nothing.
  const flat = perf.points.length > 1 && perf.points.every((point) => centsSign(Number(point[1]) - Number(perf.start_equity)) === 0);
  const key = JSON.stringify([perf.points, perf.transfers, perf.history_too_short]);
  if (state.chartKey === key) return;
  state.chartKey = key;
  caption.hidden = false;
  if (perf.history_too_short || perf.points.length < 2 || (flat && perf.trades === 0)) {
    holder.replaceChildren();
    caption.textContent = "";
    caption.hidden = true;
    return;
  }
  const width = 320;
  const height = 72;
  const inset = 4;
  const start = Number(perf.start_equity);
  // The result, not the balance: each point less the start and the money moved in or out by then, so
  // a deposit is not drawn as profit nor a withdrawal as a loss.
  const moves = perf.transfers.map((transfer) => [transfer.ts_ms, Number(transfer.amount_usd)]);
  const movedBy = (ms) => moves.reduce((sum, [at, usd]) => (at <= ms && Number.isFinite(usd) ? sum + usd : sum), 0);
  const values = perf.points.map(([ms, value]) => Number(value) - start - movedBy(ms));
  // At least 1% of the start either side of zero, so a few cents of noise cannot look like a cliff.
  const floor = Math.max(start * 0.01, 0.5);
  const low = Math.min(...values, -floor);
  const high = Math.max(...values, floor);
  const firstMs = perf.points[0][0];
  const span = perf.points[perf.points.length - 1][0] - firstMs;
  const x = (ms) => (((ms - firstMs) / span) * width).toFixed(1);
  const y = (value) => (height - inset - ((value - low) / (high - low)) * (height - 2 * inset)).toFixed(1);
  const last = values[values.length - 1];
  // Coloured by the run's result net of transfers when known, else by where the line ended.
  const net = known(perf.net_usd) ? Number(perf.net_usd) : last;
  const svg = shape("svg", {
    class: `equity-svg ${net < 0 ? "equity-down" : net > 0 ? "equity-up" : "equity-flat"}`,
    viewBox: `0 0 ${width} ${height}`,
    preserveAspectRatio: "none",
    role: "img",
    "aria-label": `Result from ${signedMoney(values[0])} to ${signedMoney(last)}, deposits and withdrawals left out`,
  });
  perf.transfers.forEach((transfer) => {
    svg.append(shape("line", {
      class: "equity-transfer", x1: x(transfer.ts_ms), x2: x(transfer.ts_ms), y1: 0, y2: height, "vector-effect": "non-scaling-stroke",
    }));
  });
  const line = perf.points.map(([ms], index) => `${x(ms)},${y(values[index])}`).join(" ");
  // Shaded between the line and zero: above it a gain, below it a loss.
  const area = `${x(perf.points[0][0])},${y(0)} ${line} ${x(perf.points[perf.points.length - 1][0])},${y(0)}`;
  const fill = shape("linearGradient", { id: "equity-fill", x1: 0, y1: 0, x2: 0, y2: 1 });
  fill.append(shape("stop", { class: "equity-stop-top", offset: 0 }), shape("stop", { class: "equity-stop-bottom", offset: 1 }));
  const defs = shape("defs", {});
  defs.append(fill);
  svg.append(defs);
  svg.append(shape("line", { class: "equity-base", x1: 0, x2: width, y1: y(0), y2: y(0), "vector-effect": "non-scaling-stroke" }));
  svg.append(shape("polygon", { class: "equity-area", points: area }));
  svg.append(shape("polyline", { class: "equity-line", points: line, "vector-effect": "non-scaling-stroke" }));
  // The scale, each label at the height of the value it names: the best and worst results, and zero
  // when it stands apart from both. Its own SVG, placed in percent of the height, so the stretched
  // line does not stretch the type (and no style attribute is needed).
  const best = Math.max(...values);
  const worst = Math.min(...values);
  const labels = shape("svg", { class: "equity-labels", "aria-hidden": "true" });
  const placed = [];
  const put = (kind, value) => {
    const at = Number(y(value));
    if (placed.some((other) => Math.abs(other - at) < 14)) return; // too close to a label already there
    placed.push(at);
    labels.append(shape("text", {
      class: `equity-label ${kind}`, x: "100%", y: `${((at / height) * 100).toFixed(1)}%`, "text-anchor": "end", "dominant-baseline": "middle",
    }, signedMoney(value)));
  };
  put("equity-high", best);
  if (centsSign(best - worst) !== 0) put("equity-low", worst);
  put("equity-zero", 0);
  holder.replaceChildren(svg, labels);
  caption.textContent = perf.transfers.length ? "Deposits and withdrawals are left out; the marks show when they came." : "";
  caption.hidden = !perf.transfers.length;
}

function shortDate(ms) {
  return new Date(ms).toLocaleDateString("en-GB", { day: "numeric", month: "short" });
}

// Closed trades, and the open one if there is one: "0 trades" beside an open position reads wrong.
function tradeCount(perf) {
  const open = state.agent && state.agent.position;
  const closed = perf.trades === 1 ? "1 closed trade" : `${perf.trades} closed trades`;
  if (open) return `from ${closed} and 1 open`;
  return perf.trades ? `from ${perf.trades} trade${perf.trades === 1 ? "" : "s"}` : "with no trades";
}

// A large figure with its unit set small beside it ("USDC"), the same text either way.
function setFigure(element, text) {
  if (element.textContent === text) return;
  const match = /^(.*\d)( USDC)$/.exec(text);
  if (!match) {
    element.replaceChildren(text);
    return;
  }
  element.replaceChildren(match[1], node("span", "figure-unit", match[2]));
}

function renderResult(perf) {
  $("result").hidden = !perf;
  if (!perf) return;
  const number = $("result-number");
  const moved = perf.transfers.length > 0;
  const hasNet = known(perf.net_usd);
  // Transfers are worked out from balance changes, so with any in the run the figure is close, not exact.
  // A run with no trade yet and nothing moved has no result to show: it says so instead of a big 0.00.
  // Only while it runs: a stopped run with no trade keeps its plain record.
  const waiting = perf.active && perf.trades === 0 && hasNet && centsSign(perf.net_usd) === 0 && !(state.agent && state.agent.position);
  setFigure(number, waiting ? "No trades yet" : hasNet ? `${moved ? "≈ " : ""}${signedMoney(perf.net_usd)}` : "Result unavailable");
  const idle = !perf.active && perf.trades === 0 && !(state.agent && state.agent.position) && hasNet && centsSign(perf.net_usd) === 0;
  number.classList.toggle("is-waiting", waiting || !hasNet || idle); // nothing to show is not a headline
  number.classList.toggle("loss", hasNet && centsSign(perf.net_usd) < 0);
  number.classList.toggle("gain", hasNet && centsSign(perf.net_usd) > 0);
  const sameDay = !perf.active && shortDate(perf.since_ms) === shortDate(perf.until_ms);
  const period = perf.active
    ? `Since ${shortDate(perf.since_ms)}`
    : sameDay ? `${shortDate(perf.since_ms)}, ${clockTime(perf.since_ms)} to ${clockTime(perf.until_ms)}` : `${shortDate(perf.since_ms)} to ${shortDate(perf.until_ms)}`;
  setText($("result-since"), waiting
    ? `${period}. It trades only when its rules line up.`
    : `${period}, after all fees, ${tradeCount(perf)}.`);
  // The value now is in the Account value tile (which also says when it could not be read); a
  // stopped run says what it ended with.
  const value = !known(perf.equity) || perf.active || perf.settled ? "" : `${money(perf.equity)} when stopped`;
  setText($("result-note"), value);
  $("result-note").hidden = !value;
  renderChart(perf);
  const hold = $("result-hold");
  hold.hidden = !known(perf.hold_usd);
  if (!hold.hidden) setText(hold, `If you just held ${asset()}: ≈ ${signedMoney(perf.hold_usd)}`);
}

function tradeKey(trade) {
  return `trade:${trade.opened_ms}`;
}

function decisionNear(decisions, outcome, ms, within) {
  return decisions.find((decision) => decision.outcome === outcome && Math.abs(decision.created_ms - ms) <= within) || null;
}

const moveWord = (decision) => OUTCOME_LABELS[decision.outcome] || "Decision";

// The card beside a move on the price chart: the plain facts, then the AI's reason. A click on the
// move opens the whole decision in the list, so the card only says that when there is one.
function tradeSize(trade, server) {
  const size = trade && known(trade.quantity) ? trade.quantity : server && known(server.quantity) ? server.quantity : null;
  return size === null ? null : `${quantity(size)} ${asset()}`;
}

function tradeResult(trade) {
  if (!trade) return ["Result", "Still open"];
  if (!known(trade.pnl_usd)) return ["Result", "Unavailable"];
  return ["Result", `≈ ${signedMoney(trade.pnl_usd)}`, toneOf(trade.pnl_usd)];
}

function entryTip(side, ms, filled, decision, trade) {
  const server = decision && decision.snapshot && decision.snapshot.server ? decision.snapshot.server : {};
  const rows = [["Price", price(filled)]];
  const size = tradeSize(trade, server);
  if (size) rows.push(["Size", size]);
  if (known(server.stop_price)) rows.push(["Stop-loss", price(server.stop_price)]);
  if (known(server.take_profit_price)) rows.push(["Take-profit", price(server.take_profit_price)]);
  rows.push(tradeResult(trade));
  return { title: `Opened ${side}`, when: clockDay(ms), rows, why: (decision && decision.reason) || null, more: Boolean(decision), seal: (decision && decision.receipt) || null };
}

function exitTip(trade, decision) {
  const side = trade.side === "short" ? "Short" : "Long";
  const size = tradeSize(trade, null);
  const rows = [
    tradeResult(trade),
    ["Price", `${price(trade.entry_price)} → ${price(trade.exit_price)}`],
    ["Held", duration(trade.closed_ms - trade.opened_ms)],
    ["Trade", size ? `${side} ${size}` : side],
  ];
  return { title: closeReasonLine(trade), when: clockDay(trade.closed_ms), rows, why: (decision && decision.reason) || null, more: Boolean(decision), seal: (decision && decision.receipt) || null };
}

function refusedTip(decision, at) {
  const why = CODE_LINES[decision.code] || decision.reason || null;
  return { title: moveWord(decision), when: clockDay(decision.created_ms), rows: [["Price", price(at)]], why, more: true, seal: decision.receipt || null };
}

function chartMarks(agent) {
  const marks = [];
  const trips = [];
  const decisions = agent.decisions.filter((decision) => decision.code !== "NO_CHANGE");
  const usedEntries = new Set();
  for (const trade of agent.trades) {
    if (!known(trade.entry_price) || !known(trade.exit_price)) continue;
    const entry = { ms: trade.opened_ms, price: Number(trade.entry_price) };
    const exit = { ms: trade.closed_ms, price: Number(trade.exit_price) };
    // An even trade (0.00) is drawn neither green nor red.
    const win = known(trade.pnl_usd) && centsSign(trade.pnl_usd) !== 0 ? centsSign(trade.pnl_usd) > 0 : null;
    trips.push({ entry, exit, win });
    const opened = decisionNear(decisions, "entered", trade.opened_ms, ENTRY_MATCH_MS);
    if (opened) usedEntries.add(opened.created_ms);
    const side = trade.side === "short" ? "short" : "long";
    const entryCard = entryTip(side, trade.opened_ms, entry.price, opened, trade);
    marks.push({ ...entry, kind: side, key: opened ? `entered:${opened.created_ms}` : tradeKey(trade), label: `Opened ${side} at ${clockDay(trade.opened_ms)}`, tip: entryCard });
    const closed = decisionNear(decisions, "closed", trade.closed_ms, ENTRY_MATCH_MS);
    marks.push({ ...exit, kind: win === null ? "exit" : win ? "win" : "loss", key: closed ? `closed:${closed.created_ms}` : `exit:${trade.closed_ms}`, label: `${closeReasonLine(trade)} at ${clockDay(trade.closed_ms)}`, tip: exitTip(trade, closed) });
  }
  const checks = [];
  for (const decision of decisions) {
    const seen = decision.snapshot && decision.snapshot.seen;
    if (decision.outcome === "hold") checks.push(decision.created_ms);
    if (!seen || !known(seen.mark) || usedEntries.has(decision.created_ms)) continue;
    const at = { ms: decision.created_ms, price: Number(seen.mark) };
    if (decision.outcome === "entered") {
      const filled = decision.snapshot.server && known(decision.snapshot.server.entry_price) ? Number(decision.snapshot.server.entry_price) : at.price;
      const side = decision.side === "short" ? "short" : "long";
      marks.push({ ...at, price: filled, kind: side, key: `entered:${decision.created_ms}`, label: `Opened ${decision.side} at ${clockDay(decision.created_ms)}`, tip: entryTip(side, decision.created_ms, filled, decision, null) });
    } else if (decision.outcome === "rejected" || decision.outcome === "unknown") {
      marks.push({ ...at, kind: "refused", key: `${decision.outcome}:${decision.created_ms}`, label: `${moveWord(decision)} at ${clockDay(decision.created_ms)}`, tip: refusedTip(decision, at.price) });
    }
  }
  return { marks, trips, checks };
}

function clockDay(ms) {
  return decisionTime(ms);
}

function candleRows(body) {
  if (!body || !Array.isArray(body.candles)) return [];
  return body.candles
    .map((row) => row.map(Number))
    .filter((row) => (row.length === 5 || row.length === 6) && row.every(Number.isFinite));
}

// The candles for the chosen length. A server that only has hourly candles still gets the longer
// lengths, folded here; a shorter length it cannot give is shown as what it is.
function shownCandles() {
  const want = INTERVALS[state.chartInterval];
  // A length the server has nothing for yet is drawn from the hourly candles, folded.
  const own = state.candleSets[state.chartInterval];
  const body = (own && candleRows(own).length ? own : state.candleSets["1h"]) || own || null;
  const rows = candleRows(body);
  const period = (body && Number(body.period_ms)) || INTERVALS["1h"];
  if (period !== want && want % period === 0) return { body, candles: aggregate(rows, want), period: want };
  return { body, candles: rows, period };
}

function chartPosition(position, opened) {
  if (!position) return null;
  return {
    entry: Number(position.entry_price),
    stop: known(position.stop_price) ? Number(position.stop_price) : null,
    take: known(position.take_profit_price) ? Number(position.take_profit_price) : null,
    openedMs: opened,
  };
}

// The day's change is read from the hourly candles when they are there, so it does not move
// when the chart switches to another candle length.
function dayChange(candles, period, last) {
  const hourly = candleRows(state.candleSets["1h"]);
  const [rows, step] = hourly.length > 1 ? [hourly, INTERVALS["1h"]] : [candles, period];
  if (rows.length < 2) return null;
  const dayAgo = rows[Math.max(0, rows.length - 1 - Math.max(1, Math.round(DAY_MS / step)))][4];
  return ((last - dayAgo) / dayAgo) * 100;
}

function setChange(label, change) {
  setText(label, change === null ? "" : `${signedPct(change)} 24h`);
  label.classList.toggle("loss", change !== null && change < 0);
  label.classList.toggle("gain", change !== null && change > 0);
}

function setQuote(candles, period, mark) {
  const last = mark !== null ? mark : candles[candles.length - 1][4];
  rollText($("chart-price"), quotePrice(last), { flash: true });
  setChange($("chart-change"), dayChange(candles, period, last));
}

function renderPriceChart(agent) {
  if ($("view-chart").hidden) return; // drawn when its page opens: a hidden chart has no size
  const holder = $("price-chart");
  const { body, candles, period } = shownCandles();
  const empty = candles.length < 2;
  $("chart-empty").hidden = !empty;
  const credit = sourceLine(body);
  setText($("chart-source"), credit || "");
  $("chart-source").hidden = empty || !credit;
  $("chart-source-help").hidden = empty; // the two sources are offered whenever the chart is
  document.querySelectorAll(".chart-sources button").forEach((button) => {
    button.setAttribute("aria-pressed", String(button.dataset.source === state.candleSource));
  });
  holder.hidden = empty;
  $("chart-tools").hidden = empty;
  document.querySelectorAll(".segmented button[data-interval]").forEach((button) => {
    button.setAttribute("aria-pressed", String(button.dataset.interval === state.chartInterval));
  });
  if (empty) {
    state.priceChartKey = "";
    return;
  }
  const mark = known(body.mark) ? Number(body.mark) : null;
  // While the socket is live the newest close is the price; the chain's mark is up to 30 s old.
  const last = state.liveState === "live" ? candles[candles.length - 1][4] : mark !== null ? mark : candles[candles.length - 1][4];
  setQuote(candles, period, last);
  const { marks, trips, checks } = chartMarks(agent);
  const position = chartPosition(agent.position, agent.position ? agent.position.opened_ms || null : null);
  if (!chartView) chartView = createPriceChart(holder, { onSelect: selectMove, indicators: state.indicators });
  const key = JSON.stringify([marks, trips, checks, position, state.candleSource, state.chartInterval, period]);
  const tip = JSON.stringify([candles[0][0], candles[candles.length - 1], candles.length, last]);
  if (key === state.priceChartKey) {
    if (tip === state.priceChartTip) return;
    if (chartView.update({ candles, last })) {
      state.priceChartTip = tip;
      return;
    }
  }
  state.priceChartKey = key;
  state.priceChartTip = tip;
  chartView.setModel({
    candles,
    periodMs: period,
    label: INTERVAL_NAMES[period] || "",
    key: `${state.candleSource}:${state.chartInterval}`,
    trades: trips,
    marks,
    checks,
    position,
    last,
    selected: state.selectedKey,
  });
}

function storedIndicators() {
  try {
    const saved = JSON.parse(localStorage.getItem("halo-indicators") || "null");
    if (Array.isArray(saved)) return saved.filter((id) => INDICATORS.some((item) => item.id === id));
  } catch {
    // Storage is blocked or holds something else: the usual set.
  }
  return [...DEFAULT_INDICATORS];
}

function setIndicators() {
  state.indicators = [...document.querySelectorAll("#chart-indicators input[name=indicator]:checked")].map((box) => box.value);
  try {
    localStorage.setItem("halo-indicators", JSON.stringify(state.indicators));
  } catch {
    // Storage is blocked: the choice lasts for this page only.
  }
  if (chartView) chartView.setIndicators(state.indicators);
}

// Full screen: the chart pane over the whole window, closed by the same button or Escape.
function setExpanded(on) {
  state.chartExpanded = on;
  $("chart-pane").classList.toggle("is-expanded", on);
  document.body.classList.toggle("chart-expanded", on);
  $("chart-expand").setAttribute("aria-pressed", String(on));
  $("chart-expand").setAttribute("aria-label", on ? "Leave full screen" : "Full screen");
}

function markSelected() {
  document.querySelectorAll(".decision.is-selected, .trade.is-selected").forEach((row) => row.classList.remove("is-selected"));
  if (state.selectedKey === null) return;
  const selector = `[data-key="${CSS.escape(state.selectedKey)}"]`;
  const row = $("decisions-list").querySelector(`details${selector}`);
  if (row) row.closest(".decision").classList.add("is-selected");
  const trade = $("trades-list").querySelector(`.trade${selector}`);
  if (trade) trade.classList.add("is-selected");
}

function revealRow(row) {
  const calm = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  row.scrollIntoView({ block: "nearest", behavior: calm ? "auto" : "smooth" });
}

// From the chart: read that move. From the list, `chartView.select` alone moves the halo.
// `reveal`: scroll the list to the row. Off when a trade is opened from the Trades page, where the
// chart is what should be in view.
function selectMove(key, { reveal = true } = {}) {
  state.selectedKey = key;
  if (chartView) chartView.select(key);
  const agent = state.agent;
  const rows = timelineRows(agent);
  const index = rows.findIndex((row) => rowKey(row) === key);
  if (index >= state.decisionRows) {
    state.decisionRows = index + 1;
    renderDecisions(agent);
  }
  const selector = `[data-key="${CSS.escape(key)}"]`;
  const details = $("decisions-list").querySelector(`details${selector}`);
  markSelected();
  if (details) {
    $("chart-history").open = true;
    details.open = true;
    if (reveal) revealRow(details.closest(".decision"));
    return;
  }
  const trade = $("trades-list").querySelector(`.trade${selector}`);
  if (trade && reveal) revealRow(trade);
}

// The key of a trade's end on the chart and in the decisions list: the decision that closed it, or
// the end itself (a stop-loss, a take-profit).
function exitKey(trade) {
  const decisions = state.agent.decisions.filter((decision) => decision.code !== "NO_CHANGE");
  const closed = decisionNear(decisions, "closed", trade.closed_ms, ENTRY_MATCH_MS);
  return closed ? `closed:${closed.created_ms}` : `exit:${trade.closed_ms}`;
}

// A trade from the Trades page, read on the chart: the Chart page, scrolled to the top, with the
// trade's end ringed and its row open in the decisions list.
function openTrade(trade) {
  showView("chart");
  render();
  window.scrollTo(0, 0);
  selectMove(exitKey(trade), { reveal: false });
}

function onTradesClick(event) {
  if (!event.target.closest(".trade-open")) return;
  const row = event.target.closest(".trade");
  if (!row || !state.agent) return;
  const trade = state.agent.trades.find((item) => tradeKey(item) === row.dataset.key);
  if (!trade) return;
  event.preventDefault();
  openTrade(trade);
}

function onFeedClick(event) {
  const summary = event.target.closest("summary");
  if (!summary) return;
  const details = summary.parentElement;
  if (details.dataset.key.startsWith("held:")) return;
  state.selectedKey = details.open ? null : details.dataset.key; // the click runs before it toggles
  if (chartView) chartView.select(state.selectedKey);
  markSelected();
}

// Says where the candles came from. Orders always fill on this server's own network.
function sourceLine(body) {
  if (!body) return null;
  const ticker = state.config && state.config.market ? state.config.market.ticker : "";
  const testnet = !state.config || state.config.network !== "mainnet";
  const quiet = "Flat grey stretches had no trades.";
  if (body.source === "binance") return `Prices from Binance (${asset()}USDT). Your trades run on Injective.`;
  if (body.source === "injective" && body.source_network === "mainnet") {
    return testnet ? `Prices from Injective's live market. ${quiet} Your trades run on its test network.` : `Prices from Injective (${ticker}). ${quiet}`;
  }
  if (body.source === "example-injective") return `Example candles drawn the way Injective's own chart draws a thin market. ${quiet}`;
  return null;
}

function storedCandleSource() {
  try {
    return localStorage.getItem("halo-candles") === "injective" ? "injective" : "binance";
  } catch {
    return "binance"; // storage is blocked: the usual candles
  }
}

function setCandleSource(name) {
  if (!state.candleSetsBySource[name] || name === state.candleSource) return;
  state.candleSource = name;
  state.candleSets = state.candleSetsBySource[name];
  try {
    localStorage.setItem("halo-candles", name);
  } catch {
    // Storage is blocked: the choice lasts for this page only.
  }
  render();
  refreshCandles();
}

function setChartInterval(name) {
  if (!INTERVALS[name] || name === state.chartInterval) return;
  state.chartInterval = name;
  render();
  refreshCandles();
}

function renderLimitMeter(daily) {
  const holder = $("limit-meter");
  if (!daily || !known(daily.limit_usd) || Number(daily.limit_usd) <= 0) {
    holder.replaceChildren();
    $("limit-left").hidden = true;
    return;
  }
  const used = Math.max(0, Math.min(1, Number(daily.used_usd) / Number(daily.limit_usd)));
  const left = Math.max(0, Number(daily.limit_usd) - Number(daily.used_usd));
  $("limit-left").hidden = false;
  setText($("limit-left"), `${money(left)} left today`);
  const svg = shape("svg", { class: "meter", viewBox: "0 0 100 4", preserveAspectRatio: "none", "aria-hidden": "true" });
  svg.append(shape("rect", { class: "meter-track", width: 100, height: 4 }));
  svg.append(shape("rect", { class: `meter-used${used >= 0.75 ? " meter-near" : ""}`, width: (used * 100).toFixed(1), height: 4 }));
  holder.replaceChildren(svg);
}


// "1 of 2 won" while there are fewer than five closed trades, where a percent would read as a
// measure it is not; the percent from five on.
const WIN_RATE_FROM = 5;
function winRate(wins, trades, rate) {
  if (known(wins) && Number(trades) < WIN_RATE_FROM) return `${wins} of ${trades} won`;
  return `${Math.round(Number(rate) * 100)}%`;
}

function renderKpis(agent) {
  const { stats } = agent;
  const rated = stats && known(stats.win_rate) && stats.trades > 0;
  setFact("agent-winrate", rated ? winRate(stats.wins, stats.trades, stats.win_rate) : null);
  renderLimitMeter(agent.daily_loss);
}

function positionMark(position) {
  const entry = Number(position.entry_price);
  const size = Number(position.quantity);
  if (!known(position.unrealized_pnl_usd) || !size) return entry;
  const moved = Number(position.unrealized_pnl_usd) / size;
  return position.side === "short" ? entry - moved : entry + moved;
}

function renderWaiting(agent, position) {
  const box = $("waiting");
  const latest = agent.decisions.find((decision) => decision.code !== "NO_CHANGE");
  const setup = !position && !agent.position_unavailable && isRunning() && latest && latest.snapshot ? latest.snapshot.setup : null;
  const market = !position && !agent.position_unavailable && isRunning() && !agent.halted_by_operator ? marketWait() : "";
  box.hidden = !setup && !market;
  if (market) {
    setText($("waiting-title"), market);
    $("waiting-list").replaceChildren();
    return;
  }
  if (!setup) return;
  const failing = (setup.checks || []).filter((check) => check.ok === false).length;
  setText($("waiting-title"), setup.ready ? "The rules allow a trade; the AI decides." : failing ? "Waiting for the rules to line up" : "Waiting for a trade signal");
  $("waiting-list").replaceChildren(...(setup.checks || []).map(checkRow).filter(Boolean));
}

function exitRuleLine(agent, position) {
  const latest = agent.decisions.find((decision) => decision.snapshot && decision.snapshot.setup);
  const signal = position && latest ? latest.snapshot.setup.exit_signal : null;
  if (signal === null || signal === undefined) return null;
  if (!signal) return "Not reached";
  return isRunning() && !agent.halted_by_operator ? "Reached. It closes at the next check." : "Reached";
}

function renderPosition(agent) {
  const { position } = agent;
  setFact("agent-exit", exitRuleLine(agent, position));
  const ladder = $("position-ladder");
  const age = $("position-age");
  const opened = position && known(position.opened_ms) ? Number(position.opened_ms) : null;
  setText(age, opened !== null ? `${duration(agent.now_ms - opened)} in` : "");
  drawPositionLadder(ladder, position);
  renderWaiting(agent, position);
}

// No decision yet: what comes next, unless the agent is stopped or the position is not its own.
function emptyDecisions(agent, next) {
  if (agent.position && !known(agent.position.opened_ms)) return "No decisions yet. Your agent did not open this position.";
  return isRunning() ? `No decisions yet. ${next}` : "No decisions yet.";
}

// ---- The agent's sentence at the top of the overview. Built from what the server reports, never
// from the model: what it holds and where it gets out, or what it waits for.
function agentSentence(agent) {
  if (agent.halted_by_operator === true) return "Trading is paused by HaloTrade, so I'm not opening anything.";
  const { position } = agent;
  const stop = position && known(position.stop_price) ? price(position.stop_price) : null;
  const take = position && known(position.take_profit_price) ? price(position.take_profit_price) : null;
  if (!isRunning()) {
    const why = stopWhy(agent);
    if (agent.position_unavailable) return why ? `${why} Your position could not be read just now.` : "I'm stopped, and your position could not be read just now.";
    if (!position) return `${why || "I'm stopped."} Nothing is open.`;
    return `${why || "I'm stopped."} Your ${position.side} from ${price(position.entry_price)} is still open${stop ? `, with its stop-loss at ${stop}` : ", with no stop-loss"}.`;
  }
  if (!position && chainHalted()) return "I'm waiting for Injective to make blocks again.";
  if (!position && state.accessEnded) return "I need trading access before I can open a trade.";
  if (agent.position_unavailable) return "I couldn't read your position just now. I'll look again at the next check.";
  const recent = agent.decisions[0];
  if (!position && recent?.code === "OUTCOME_UNKNOWN") return CODE_LINES.OUTCOME_UNKNOWN;
  if (!position && recent?.outcome === "rejected" && recent.code !== "SETUP_NOT_MET") {
    return CODE_LINES[recent.code] || OUTCOME_LINES.rejected;
  }
  if (!agent.position && checkTrouble(agent) === "failed") return "My last check of the market failed. I'll try again at the next one.";
  if (!position && recent?.outcome === "skipped" && CODE_LINES[recent.code]) return CODE_LINES[recent.code];
  if (!position && marketWait()) return marketWait();
  if (position) {
    const opening = `I'm holding a ${position.side} from ${price(position.entry_price)}.`;
    if (!stop) return `${opening} Its stop-loss is not in place yet.`;
    return take ? `${opening} I'll get out at ${stop} or ${take}.` : `${opening} I'll get out at ${stop}, or when my exit rule says so.`;
  }
  const latest = recent?.snapshot?.setup ? recent : null;
  const checks = latest ? (latest.snapshot.setup.checks || []).filter((check) => CHECK_LABELS[check.id] && check.ok !== null && check.ok !== undefined) : [];
  if (recent?.outcome === "hold" && latest === recent && latest.snapshot.setup.ready) return "The rules allowed a trade, but I chose to wait.";
  if (latest && latest.snapshot.setup.ready) return `My rules line up for a ${latest.snapshot.setup.side || "trade"}. I'm deciding whether to take it.`;
  if (checks.length) {
    const missing = checks.find((check) => check.ok === false);
    if (missing) return `I'm waiting for the ${CHECK_LABELS[missing.id].label.toLowerCase()} to match your rules.`;
  }
  // When the first check is due is on the status line above: the sentence says only what it does.
  return agent.last_checked_ms ? `I'm waiting for a ${asset()} signal that fits your rules.` : "I'm on. I'll take my first look at the market in a moment.";
}

// ---- The moment card: the trade that just ended, or the agent's first trade, shown once per wallet.
function momentsSeen() {
  try {
    return JSON.parse(localStorage.getItem(`halo-moments:${state.eth}`) || "[]");
  } catch {
    return []; // storage blocked: the card shows each visit, which is no harm
  }
}

function markMomentSeen(key) {
  try {
    const seen = momentsSeen().filter((item) => item !== key).slice(-40);
    localStorage.setItem(`halo-moments:${state.eth}`, JSON.stringify([...seen, key]));
  } catch {
    // Blocked storage: dismissed for this page only.
  }
  state.momentDismissed = key;
}

// The one moment worth a card now, or null. A trade that ended in the last day comes first; the first
// trade's card shows only while no trade has closed yet.
function currentMoment(agent) {
  const seen = new Set(momentsSeen());
  const skip = (key) => seen.has(key) || state.momentDismissed === key;
  const now = known(agent.now_ms) ? Number(agent.now_ms) : Date.now();
  const ended = agent.trades.filter((trade) => known(trade.closed_ms)).sort((a, b) => b.closed_ms - a.closed_ms)[0];
  if (ended && now - ended.closed_ms < MOMENT_MS && !skip(`end:${ended.closed_ms}`)) return { kind: "end", key: `end:${ended.closed_ms}`, trade: ended };
  if (!ended && agent.position) {
    const opened = agent.decisions.find((decision) => decision.outcome === "entered");
    const key = `first:${opened ? opened.created_ms : agent.position.opened_ms || agent.position.entry_price}`;
    if (!skip(key)) return { kind: "first", key, decision: opened || null };
  }
  return null;
}

function renderMoment(agent) {
  const card = $("moment");
  const moment = state.demo ? null : currentMoment(agent); // the example opens on Clawbie, not on a past trade
  card.hidden = !moment;
  if (!moment) return;
  if (card.dataset.key === moment.key) return; // drawn already: a poll leaves it be
  card.dataset.key = moment.key;
  // One line: what happened and when, then the result in its colour, then the particulars in a few
  // words. The entry, stop and target of an open trade are already in the sentence and the position
  // below, so the first trade's line names only the trade.
  if (moment.kind === "end") {
    const { trade } = moment;
    const pnl = known(trade.pnl_usd);
    card.dataset.tone = pnl ? toneOf(trade.pnl_usd) : "";
    const side = trade.side === "short" ? "short" : "long";
    const path = known(trade.entry_price) && known(trade.exit_price) ? ` from ${price(trade.entry_price)} to ${price(trade.exit_price)}` : "";
    const held = `held ${duration(trade.closed_ms - trade.opened_ms)}`;
    setText($("moment-kicker"), `${closeReasonLine(trade)}, ${decisionTime(trade.closed_ms)}`);
    setText($("moment-title"), pnl ? `≈ ${signedMoney(trade.pnl_usd)}` : "Result unavailable");
    setText($("moment-text"), pnl ? `after all fees, on a ${side}${path}, ${held}.` : `A ${side}${path}, ${held}.`);
  } else {
    const { position } = agent;
    card.dataset.tone = "";
    const when = moment.decision ? moment.decision.created_ms : position.opened_ms;
    setText($("moment-kicker"), known(when) ? `Your agent's first trade, ${decisionTime(Number(when))}` : "Your agent's first trade");
    setText($("moment-title"), `Opened a ${position.side === "short" ? "short" : "long"}`);
    setText($("moment-text"), "");
  }
}

function openMoment() {
  const agent = state.agent;
  const moment = agent ? currentMoment(agent) : null;
  if (!moment) return;
  if (moment.kind === "end") {
    openTrade(moment.trade);
    return;
  }
  showView("chart");
  render();
  window.scrollTo(0, 0);
  if (moment.decision) selectMove(`entered:${moment.decision.created_ms}`, { reveal: false });
}

function dismissMoment() {
  const key = $("moment").dataset.key;
  if (key) markMomentSeen(key);
  $("moment").hidden = true;
}

// The overview: the position in a few lines and the newest decision, each linking to its page.
function renderNow(agent) {
  const { position } = agent;
  setText($("now-position-line"), agent.position_unavailable ? NOT_READ : position ? positionLine(position) : "No open position");
  const pnl = $("now-pnl");
  pnl.hidden = !position || !known(position.unrealized_pnl_usd);
  if (!pnl.hidden) {
    const drift = Number(position.unrealized_pnl_usd);
    // The price move alone: fees come off it, so the result above (after all fees) can read lower.
    const value = $("now-pnl-value");
    rollText(value, signedMoney(position.unrealized_pnl_usd));
    value.classList.toggle("gain", centsSign(drift) > 0);
    value.classList.toggle("loss", centsSign(drift) < 0);
  }
  $("now-levels").hidden = !position;
  drawPositionLadder($("now-ladder"), position);
  fillRisk(agent, { stop: "now-stop", stopTile: "now-stop", stopMoney: "now-stop-money", take: "now-take", takeMoney: "now-take-money", size: "now-size", sizeNote: "now-size-note" });
  const wait = $("now-wait");
  wait.hidden = Boolean(position) || $("waiting").hidden;
  if (!wait.hidden) setText(wait, $("waiting-title").textContent);
  renderNowQuote();

  const rows = groupDecisions(agent.decisions.filter((decision) => decision.code !== "NO_CHANGE"));
  $("now-decision-empty").hidden = rows.length > 0;
  if (!rows.length) setText($("now-decision-empty"), emptyDecisions(agent, "The first check shows here."));
  const sealedAt = rows.length && rows[0].items[0].receipt && rows[0].items[0].receipt.sealed ? rows[0].items[0].receipt.sealed.at_ms : null;
  const key = rows.length ? JSON.stringify([rowKey(rows[0]), rows[0].items.length, rows[0].items[0].created_ms, sealedAt]) : "";
  if (state.nowKey === key) return;
  state.nowKey = key;
  const body = $("now-decision-body");
  if (!rows.length) {
    body.replaceChildren();
    return;
  }
  const first = rows[0].items[0];
  const label = OUTCOME_LABELS[first.outcome] || "Decision";
  const item = node("div", "decision");
  item.dataset.outcome = first.outcome;
  if (first.side) item.dataset.side = first.side;
  item.append(decisionHead(rows[0].items.length > 1 ? `${label} ×${rows[0].items.length}` : label, first.side, timeNode(first.created_ms), first.receipt || null), ...decisionLines(first));
  // The rules it checked, so the card says why at a glance.
  const checks = first.snapshot && first.snapshot.setup && Array.isArray(first.snapshot.setup.checks) ? first.snapshot.setup.checks.map(checkRow).filter(Boolean) : [];
  if (checks.length) {
    const list = node("ul", "checks now-checks");
    list.append(...checks);
    item.append(list);
  }
  body.replaceChildren(item);
}

// The price on the overview: the live bar's close while the socket is live, else the chain's mark.
// The price on screen now: the live bar's close while live, else the market's mark, else the last close.
function marketNow() {
  const { body, candles } = shownCandles();
  const newest = candles.length ? Number(candles[candles.length - 1][4]) : null;
  const mark = body && known(body.mark) ? Number(body.mark) : null;
  return state.liveState === "live" && newest !== null ? newest : mark !== null ? mark : newest;
}

function renderNowQuote() {
  const { candles, period } = shownCandles();
  const value = marketNow();
  rollText($("now-price"), value === null ? "" : quotePrice(value), { flash: true });
  // The same quote at the top of the pages, so every page shows the market.
  $("views-quote").hidden = value === null;
  rollText($("views-price"), value === null ? "" : quotePrice(value), { flash: true });
  setChange($("views-change"), value === null ? null : dayChange(candles, period, value));
}

// Where the price sits between the stop and the target, on the Chart page and the overview alike.
function drawPositionLadder(ladder, position) {
  ladder.hidden = !position || !known(position.stop_price);
  if (ladder.hidden) {
    ladder.replaceChildren();
    return;
  }
  drawLadder(ladder, {
    stop: Number(position.stop_price),
    entry: Number(position.entry_price),
    take: known(position.take_profit_price) ? Number(position.take_profit_price) : null,
    mark: positionMark(position),
    label: quotePrice(positionMark(position)), // the price now, over its dot
    format: price, // each end names its price: the stop on the left, the target on the right
  });
}

const TREND_PHRASES = { up: "an uptrend", down: "a downtrend", flat: "a flat market" };

// A lesson, and the trade it came from: when it closed, which way, and what it made.
function lessonRow(entry) {
  const item = node("li", "lesson");
  item.append(node("p", "", entry.lesson));
  const side = entry.side === "short" ? "short" : "long";
  const from = node("p", "lesson-from", known(entry.closed_ms) ? `From your ${shortDate(Number(entry.closed_ms))} ${side}` : `From a past ${side}`);
  if (known(entry.pnl_usd)) from.append(": ", node("span", `lesson-r ${toneOf(entry.pnl_usd)}`.trim(), signedMoney(entry.pnl_usd)));
  item.append(from);
  return item;
}

function playbookRow(row) {
  const item = node("li");
  const side = row.side === "short" ? "Short" : "Long";
  item.append(node("span", "play-name", `${side} in ${TREND_PHRASES[row.trend] || "any market"}`));
  item.append(node("span", "play-count", `${row.trades} trade${row.trades === 1 ? "" : "s"}`));
  item.append(node("span", "play-win", `${Math.round(Number(row.win_rate) * 100)}% won`));
  if (known(row.avg_pnl_usd)) item.append(node("span", `play-r ${toneOf(row.avg_pnl_usd)}`.trim(), `${signedMoney(row.avg_pnl_usd)} avg`));
  return item;
}

function renderBacktest(agent) {
  $("backtest-pane").hidden = !agent || !agent.preset;
  if (!dashBacktest) return;
  dashBacktest.refresh();
  if (state.view === "backtest" && !$("backtest-pane").hidden && !state.sessionLost) dashBacktest.runOnce();
}

function renderMemory(agent) {
  const memory = agent.memory || { cases: 0, lessons: [], playbook: [] };
  const lessons = memory.lessons || [];
  const playbook = memory.playbook || [];
  setText($("memory-count"), memory.cases ? `${memory.cases} trade${memory.cases === 1 ? "" : "s"} reviewed` : "");
  $("memory-empty").hidden = lessons.length > 0 || playbook.length > 0;
  $("memory-lessons").hidden = lessons.length === 0;
  $("memory-playbook").hidden = playbook.length === 0;
  $("memory-lessons-title").hidden = lessons.length === 0;
  $("memory-playbook-title").hidden = playbook.length === 0;
  $("memory-lessons").replaceChildren(...lessons.slice(0, 3).map(lessonRow));
  $("memory-playbook").replaceChildren(...playbook.slice(0, 4).map(playbookRow));
}

function drawDashboard() {
  if (state.agent && !$("agent").hidden && !state.sessionLost) {
    renderPriceChart(state.agent);
    renderPosition(state.agent);
  }
}

function positionOpenKnown() {
  return Boolean(state.agent && state.agent.position) || state.revokedPosition === true;
}

// Reads no more than what the page already has. The withdrawal itself never touches our server.
function feedLink(url) {
  try {
    const parsed = new URL(url);
    return parsed.protocol === "https:" && FEED_HOSTS.includes(parsed.hostname) ? parsed.href : null;
  } catch {
    return null;
  }
}

function ago(ms, now) {
  const minutes = Math.max(0, Math.round((now - ms) / 60000));
  return minutes < 60 ? `${minutes} min ago` : `${Math.round(minutes / 60)} h ago`;
}

function headlineRow(headline, now) {
  const item = node("li");
  const url = feedLink(headline.link);
  if (url) {
    const link = node("a", "", headline.title);
    link.href = url;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    item.append(link);
  } else {
    item.append(node("span", "", headline.title));
  }
  // Where and when first, quietly; the headline under it.
  item.prepend(node("span", "market-source", `${headline.source}, ${ago(headline.published_ms, now)} `));
  return item;
}

function renderMarket() {
  const panel = $("market");
  const agent = state.agent;
  const market = agent && !state.sessionLost && !state.revoked && hasStarted() ? agent.market : null;
  panel.hidden = !market;
  if (!market) {
    state.marketKey = "";
    return;
  }
  const key = JSON.stringify(market);
  if (key === state.marketKey) return; // Rebuilt only on a change, so a poll keeps any selection.
  state.marketKey = key;
  setFact("market-read", BIAS_LABELS[market.bias] || null);
  setFact("market-risk", EVENT_RISK_LABELS[market.event_risk] || null);
  const themes = (market.themes || []).map((theme) => THEME_LABELS[theme]).filter(Boolean);
  setFact("market-themes", themes.length ? themes.join(", ") : null);
  setFact("market-funding", known(market.funding_avg_bps) ? bps(market.funding_avg_bps) : null);
  showFact("market-fear", known(market.fear_greed));
  setText($("market-fear-value"), known(market.fear_greed) ? String(market.fear_greed) : "");
  const summary = $("market-summary");
  summary.hidden = !market.summary;
  setText(summary, market.summary || "");
  const headlines = market.headlines || [];
  $("market-news").replaceChildren(...headlines.slice(0, 5).map((headline) => headlineRow(headline, agent.now_ms)));
  $("market-news").hidden = headlines.length === 0;
  // Breaking news is for reading only: the server never shows it to the agent.
  const flash = market.flash || [];
  $("market-flash").replaceChildren(...flash.slice(0, 5).map((headline) => headlineRow(headline, agent.now_ms)));
  $("market-flash-block").hidden = flash.length === 0;
}

function renderFunds() {
  const connected = Boolean(state.eth);
  const read = state.equityRead && known(state.available);
  const show = connected && (read ? Number(state.available) > 0 : state.revoked || walletExists());
  $("funds").hidden = !show;
  // During setup the next step is never taking the money out: until the agent has started, the money
  // is one quiet line under the steps, still a tap away (CSS), unless it has to come out to go on.
  const quiet = !hasStarted() && !state.revoked && !state.overLimit && !state.withdrawOpen && stepEl("deposit").dataset.state !== "blocked";
  $("funds").classList.toggle("is-quiet", quiet);
  if (!show) return;
  const available = $("funds-available");
  const last = !read && state.revoked && known(state.lastAvailable);
  available.classList.toggle("is-unread", !read && !last);
  const text = read ? `${money(state.available)} available` : last ? `${money(state.lastAvailable)} available at ${clockTime(state.lastAvailableMs)}` : "Balance could not be read";
  if (available.textContent !== text) {
    if (read) available.replaceChildren(amount(state.available), node("span", "funds-unit", " USDC"), node("span", "funds-word", " available"));
    else if (last) available.replaceChildren(amount(state.lastAvailable), node("span", "funds-unit", " USDC"), node("span", "funds-word", ` available at ${clockTime(state.lastAvailableMs)}`));
    else available.replaceChildren(text);
  }
  $("withdraw-open").hidden = state.withdrawOpen;
  $("withdraw-form").hidden = !state.withdrawOpen;
  $("withdraw-warning").hidden = !positionOpenKnown();
  $("withdraw-running").hidden = !isRunning();
  $("withdraw-max").hidden = !read;
  setText($("withdraw-to"), state.eth ? `To your wallet ${shortAddress(state.eth)}.` : "");
}

// The account's value now: read live from the chain while the agent runs, else the last balance.
// The account's value now. The server sends it from the same chain read as the position and the
// day's loss, so those figures always agree; an older server (or the example) falls back as before.
function accountValue(agent) {
  if (agent && "equity_usd" in agent) return known(agent.equity_usd) ? Number(agent.equity_usd) : null;
  if (agent && agent.performance && agent.performance.active && known(agent.performance.equity)) return Number(agent.performance.equity);
  return state.equityRead && known(state.balance) ? Number(state.balance) : null;
}

// "≈ −1.58 USDC if hit", in the colour of a loss or a gain; empty when it cannot be worked out.
function ifHit(element, value) {
  const shown = value !== null && Number.isFinite(value);
  setText(element, shown ? `≈ ${signedMoney(value)} if hit` : "");
  element.classList.toggle("gain", shown && centsSign(value) > 0);
  element.classList.toggle("loss", shown && centsSign(value) < 0);
}

// The three tiles under a position, on the Overview and the Chart page alike: where the stop-loss is
// and what it would cost, where the take-profit is and what it would make (before the closing fee),
// and how big the trade is next to the account.
function fillRisk(agent, ids) {
  const { position } = agent;
  if (!position) return;
  const stop = stopState(agent);
  const entry = Number(position.entry_price);
  const size = Number(position.quantity);
  const dir = position.side === "short" ? -1 : 1;
  setText($(ids.stop), stopText(position, stop));
  $(ids.stopTile).classList.toggle("alarm", stop === "missing");
  let atStop = null;
  if (stop === null) atStop = known(position.loss_if_stopped_usd) ? -Number(position.loss_if_stopped_usd) : (Number(position.stop_price) - entry) * size * dir;
  ifHit($(ids.stopMoney), atStop);
  const take = known(position.take_profit_price) ? Number(position.take_profit_price) : null;
  setText($(ids.take), take === null ? "None" : price(take));
  ifHit($(ids.takeMoney), take === null ? null : (take - entry) * size * dir);
  const worth = Math.abs(positionMark(position) * size);
  setText($(ids.size), Number.isFinite(worth) ? money(worth) : "Unavailable");
  const value = accountValue(agent);
  setText($(ids.sizeNote), value && Number.isFinite(worth) ? `${(worth / value).toFixed(1)}× your account` : "");
}

// Whether Injective is still making blocks, read from its own node, at most once a minute while the
// dashboard shows. A node that cannot be reached says nothing either way: only an old block time does.
async function checkChain() {
  if (!state.rest || state.demo || !state.agent || Date.now() - (state.chainCheckedMs || 0) < CHAIN_CHECK_MS) return;
  let block;
  try {
    block = await fetchLatestBlock(state.rest);
  } catch {
    return;
  }
  if (!Number.isFinite(block.timeMs)) return;
  state.chainCheckedMs = Date.now(); // the next look is a minute after one that told us something
  const now = Date.now() + (state.clockOffsetMs || 0); // the server's clock, not a viewer's wrong one
  const stalled = now - block.timeMs > CHAIN_STALL_MS ? block.timeMs : null;
  if (stalled === state.chainStalledSince) return;
  state.chainStalledSince = stalled;
  render();
}

// Who keeps which promise: Injective holds the grant's limits; our server holds the trading rules.
function renderGuards() {
  const { config, checked, agent } = state;
  // Not on the landing or in the setup: folded on the Account page once the agent has started.
  const show = Boolean(config && checked) && !state.revoked && !state.demo && walletExists() && hasStarted();
  $("guards").hidden = !show;
  if (!show) return;
  const days = Math.round(checked.ttlSeconds / 86400);
  const ends = state.grantExpiresMs ? `It ends by itself on ${formatDate(state.grantExpiresMs)}.` : `It ends by itself ${days} days after you sign it.`;
  const chain = [
    "Our server cannot withdraw or move your funds.",
    `It can only place and cancel orders on ${config.market.ticker}, for your agent's account.`,
    ends,
    "Each trade's stop-loss rests on Injective, so it works even if our server is down.",
  ];
  const plan = config.plan || {};
  const chosen = !isRunning() && state.config.presets ? chosenTuning() : null;
  const risk = chosen && chosen.risk
    ? chosen.risk
    : agent && agent.tuning && agent.tuning.risk ? agent.tuning.risk : { per_trade: plan.risk_per_trade, daily_loss: plan.daily_loss, leverage: plan.max_leverage };
  const pct = (value) => `${Number((Number(value) * 100).toFixed(2))}%`;
  const server = [];
  if (known(risk.per_trade)) server.push(`A trade may lose at most ${pct(risk.per_trade)} of the account.`);
  if (known(risk.daily_loss)) server.push(`Once a day's losses reach ${pct(risk.daily_loss)}, no new trade that day.`);
  if (known(plan.max_drawdown)) server.push(`If the account falls ${pct(plan.max_drawdown)} from its high, it opens no more trades.`);
  if (known(risk.leverage)) server.push(`Positions stay within ${Number(risk.leverage)}× the account.`);
  if (Number(plan.cooldown_windows) > 0) server.push("After a loss it rests before the next trade.");
  $("guards-chain").replaceChildren(...chain.map((line) => node("li", "", line)));
  $("guards-server").replaceChildren(...server.map((line) => node("li", "", line)));
}

function stopText(position, stop) {
  if (stop === "placing") return "Being placed";
  if (stop === "missing") return "Missing";
  return price(position.stop_price);
}

// The bars above every page: a position with no stop-loss, and figures that could not be refreshed.
function renderAlerts(lost) {
  const { agent } = state;
  const naked = !lost && stopState(agent) === "missing";
  $("stop-alarm").hidden = !naked;
  if (naked) {
    const { side } = agent.position;
    const against = side === "short" ? "rises" : "falls";
    setText($("stop-alarm-title"), `Your ${side} has no stop-loss.`);
    // A position the agent opened gets its stop back from our server; one opened elsewhere does not.
    setText($("stop-alarm-text"), known(agent.position.opened_ms)
      ? `Nothing limits the loss if the price ${against}. HaloTrade is putting a new one on Injective. If it is not back in a few minutes, close the position.`
      : `Nothing limits the loss if the price ${against}. Close the position if you do not want that risk.`);
  }
  const halted = !lost && chainHalted();
  $("chain-bar").hidden = !halted;
  $("access-bar").hidden = lost || agent === null || !state.accessEnded;
  setText($("access-bar-text"), agent && agent.position ? "Your open position keeps its stop-loss on Injective. Allow trading again to restart." : "Allow trading again to restart.");
  $("halt-bar").hidden = lost || agent === null || agent.halted_by_operator !== true;
  $("funds-bar").hidden = !fundsLow();
  if (fundsLow()) setText($("funds-bar-title"), `Your balance is under the ${state.config.min_deposit_usd} USDC minimum, so your agent cannot start.`);
  if (halted) setText($("chain-title"), `Injective has made no new block since ${clockTime(state.chainStalledSince)}.`);
  const stale = !lost && Boolean(state.agentReadFailed);
  $("stale-bar").hidden = !stale;
  $("agent").classList.toggle("is-stale", stale && agent !== null);
  if (stale) {
    setText($("stale-text"), agent ? `Could not refresh. Showing what was read at ${clockTime(state.agentReadMs)}.` : "Could not read your agent. Trying again shortly.");
    $("stale-retry").disabled = Boolean(state.retrying);
    setText($("stale-retry"), state.retrying ? "Trying" : "Try again");
  }
}

function renderAgent() {
  const panel = $("agent");
  const { agent } = state;
  const lost = state.sessionLost;
  const show = walletExists() && !state.revoked && (lost || (hasStarted() && (agent !== null || state.agentReadFailed)));
  panel.hidden = !show;
  $("headline").hidden = !show;
  renderSetup(show);
  renderViews(show, lost);
  $("view-account").classList.toggle("is-revoked", state.revoked);
  if (!show) {
    $("agent-telegram").hidden = true;
    $("agent-record").hidden = true;
    renderSettings(null); // a revoked wallet has no agent to set
    return;
  }

  const running = isRunning();
  renderStatus();
  const word = sideStatus();
  const side = $("views-status");
  side.hidden = !word;
  side.dataset.tone = $("headline").dataset.tone;
  setText(side, word);
  $("agent-signin").hidden = !lost;
  if (lost) {
    // Signing out of this page stops nothing: the agent goes on as it was.
    setText($("agent-signin-text"), state.userStatus === "active"
      ? "Your agent keeps running while you are signed out. Sign in to see its trades and decisions again."
      : "Your agent is stopped. Sign in to see its trades and decisions again.");
  }

  renderAlerts(lost);

  const shown = !lost && agent !== null;
  $("dash-skeleton").hidden = lost || agent !== null || Boolean(state.agentReadFailed);
  renderResult(shown ? agent.performance : null);
  $("agent-say").hidden = !shown;
  if (!shown) {
    $("first-wait").hidden = true;
    $("headline").classList.remove("before-first-trade");
  }
  $("agent-facts").hidden = !shown;
  $("agent-decisions").hidden = !shown;
  renderDashFlow(shown ? agent : null);
  $("agent-trades").hidden = !shown;
  $("chart-pane").hidden = !shown;
  $("position-pane").hidden = !shown;
  $("memory").hidden = !shown;
  $("now").hidden = !shown;
  $("stop-btn").hidden = !running;
  $("start-again-btn").hidden = !shown || running;
  // L5: signed out, the stop that needs no session sits in the sign-in panel, beside the way back in.
  const actions = $("agent-actions");
  const actionsHome = lost ? $("agent-signin-actions") : $("headline").querySelector(".dash-controls");
  if (actions.parentElement !== actionsHome) {
    if (lost) actionsHome.append(actions);
    else actionsHome.prepend(actions);
  }
  renderSettings(shown ? agent.settings : null);

  let position = null;
  if (shown) {
    position = agent.position;
    const noStop = stopState(agent) !== null;
    renderStrategyFact(agent);
    // While running, /onboard/agent reads the chain live; /onboard/status can be 10 s behind it.
    const value = accountValue(agent);
    showFact("agent-equity", true);
    setFigure($("agent-equity"), value !== null ? money(value) : NOT_READ);
    setFact("agent-position", agent.position_unavailable ? NOT_READ : position ? positionLine(position) : "No open position");
    $("position-pane").classList.toggle("is-empty", !position && !agent.position_unavailable);
    setFact("agent-pnl", position ? signedMoney(position.unrealized_pnl_usd) : null);
    const drift = position ? Number(position.unrealized_pnl_usd) : 0;
    $("agent-pnl").classList.toggle("gain", centsSign(drift) > 0);
    $("agent-pnl").classList.toggle("loss", centsSign(drift) < 0);
    $("position-risk").hidden = !position;
    fillRisk(agent, { stop: "agent-stop-price", stopTile: "agent-stop", stopMoney: "agent-loss", take: "agent-take", takeMoney: "agent-gain", size: "agent-size", sizeNote: "agent-size-note" });
    const proof = position && !noStop ? explorerUrl(position.stop_tx_hash) : null;
    $("agent-stop-link").hidden = proof === null;
    if (proof) $("agent-stop-link").href = proof;
    showFact("agent-limit", true);
    setFigure($("agent-limit"), agent.daily_loss ? `${amount(agent.daily_loss.used_usd)} / ${money(agent.daily_loss.limit_usd)}` : NOT_READ);
    renderDecisions(agent);
    renderTrades(agent.trades);
    renderKpis(agent);
    renderMemory(agent);
    renderBacktest(agent);
    markSelected();
    renderPriceChart(agent);
    renderPosition(agent);
    renderNow(agent);
    renderMoment(agent);
    const firstWait = !state.demo && running && !position && !agent.trades.length &&
      !agent.decisions.some((decision) => decision.outcome === "entered");
    $("first-wait").hidden = !firstWait;
    $("headline").classList.toggle("before-first-trade", firstWait);
    const sentence = agentSentence(agent);
    setText($("agent-say"), sentence);
    const latest = agent.decisions.find((decision) => decision.code !== "NO_CHANGE");
    const why = latest && (CODE_LINES[latest.code] || latest.reason || OUTCOME_LINES[latest.outcome]);
    const label = latest && (OUTCOME_LABELS[latest.outcome] || "Checked");
    setText($("chart-decision-line"), latest ? [label, why].filter(Boolean).join(" · ") : emptyDecisions(agent, "The first check shows here."));
  }
  renderRule(shown ? agent : null);

  // A confirmation is about one position: if that one is gone, so is the question.
  const key = position ? `${position.side}:${position.quantity}:${position.entry_price}` : "";
  if (key !== state.closeKey) {
    state.closeKey = key;
    state.closing = false;
  }
  // The close is asked where the position is read: on the Chart page there, else on the Overview.
  const home = state.view === "chart" ? $("position-pane") : $("now-position");
  if ($("close-actions").parentElement !== home) home.append($("close-actions"));
  setText($("close-ask"), position && state.closing ? closeQuestion(agent, position) : "");
  $("close-btn").hidden = !position || state.closing;
  $("stop-alarm-close").hidden = state.closing;
  $("stop-alarm-close").disabled = $("close-btn").disabled;
  $("stop-alarm-close").title = $("close-btn").title;
  $("close-confirm").hidden = !position || !state.closing;
  $("agent-actions").hidden = state.closing || (!running && !shown);

  const telegram = shown ? agent.telegram : null;
  const offered = Boolean(telegram && telegram.available);
  $("agent-telegram").hidden = !offered;
  if (offered) {
    const link = state.telegramLink;
    const live = !telegram.linked && link !== null && link.expiresMs > Date.now();
    $("telegram-state").hidden = !telegram.linked;
    if (telegram.linked) setText($("telegram-state"), telegram.display ? `Connected as ${telegram.display}` : "Connected");
    $("telegram-disconnect").hidden = !telegram.linked;
    $("telegram-connect").hidden = telegram.linked || live;
    $("telegram-open").hidden = !live;
    $("telegram-hint").hidden = !live;
  }

  // The account's public record: off until the owner turns it on, and theirs to turn off again.
  const record = shown ? agent.record : null;
  $("agent-record").hidden = !record;
  if (record) {
    $("record-share-state").hidden = !record.public;
    $("record-share-open").hidden = !record.public;
    $("record-share-open").href = record.path;
    $("record-share-on").hidden = record.public;
    $("record-share-off").hidden = !record.public;
  }
}

function render() {
  const { config } = state;
  if (!config) return;
  const existing = state.userStatus === "active" || state.userStatus === "paused";
  const connected = Boolean(state.eth);
  const marketNote = $("setup-market-note");
  marketNote.hidden = existing || !state.verified || state.demo || !marketWait();
  if (!marketNote.hidden) setText(marketNote, marketWait());
  $("test-funds").hidden = state.demo || config.network !== "testnet" || !state.verified;

  // Once a wallet is connected, a phone shows the steps, not the pitch above them (CSS).
  $("layout").classList.toggle("connected", connected);

  // Step 1
  $("invite-note").hidden = !config.invite_only;
  $("connect-info").hidden = !connected;
  $("connect-btn").hidden = connected;
  $("prove-btn").hidden = !connected || state.verified;
  if (state.verified) {
    setStep("connect", "done", `Verified ${shortAddress(state.eth)}`);
  } else if (connected) {
    setStep("connect", "active", `Connected ${shortAddress(state.eth)}`);
  } else {
    setStep("connect", "active", "Not connected");
  }

  // Step 2
  $("deposit-held").hidden = !(state.balance > 0);
  // A chip never offers more than the account still has room for (200 with 150 already in it).
  const room = Number(config.max_deposit_usd) - (Number(state.balance) || 0);
  document.querySelectorAll(".amount-chip").forEach((chip) => {
    chip.hidden = Number(chip.dataset.amount) > room + 1e-9;
  });
  const fundedEnough = existing || balanceOk();
  if (!state.verified) {
    setStep("deposit", "pending", "Waiting for step 1");
  } else if (state.balance > Number(config.max_deposit_usd) && !existing) {
    setStep("deposit", "blocked", `Above the ${config.max_deposit_usd} USDC limit. Withdraw the excess to continue.`);
  } else if (fundedEnough) {
    setStep("deposit", "done", `${formatUsdc(state.balance)} deposited`);
  } else if (state.balance > 0) {
    setStep("deposit", "active", `Below the ${config.min_deposit_usd} USDC minimum`);
  } else {
    setStep("deposit", "active", "Nothing moved yet");
  }

  // Step 3
  if (!state.verified || (!fundedEnough && !existing)) {
    setStep("grant", "pending", state.verified ? "Waiting for your deposit" : "Waiting for step 1");
  } else if (state.grantOk && state.revoked) {
    setStep("grant", "done", "Still active on Injective until removed");
  } else if (state.grantOk) {
    const until = state.grantExpiresMs ? `, expires ${formatDate(state.grantExpiresMs)}` : "";
    setStep("grant", "done", `Active${until}`);
  } else {
    setStep("grant", "active", existing ? "Expired or missing. Allow it again." : "Not allowed yet");
  }

  stepEl("grant").classList.toggle("is-left", state.revoked && state.grantOk);
  // Step 4
  const ready = state.verified && (existing || (fundedEnough && state.grantOk));
  $("agent-unavailable").hidden = Boolean(config.agent_available);
  $("start-caution").hidden = !config.agent_available;
  if (state.verified && isRunning()) {
    setStep("strategy", "done", state.agent ? strategyLabel(state.agent) : "");
  } else if (ready) {
    setStep("strategy", "active", "");
  } else {
    setStep("strategy", "pending", "Waiting for the steps above");
  }
  // A preset is always chosen, so Start is never grey for want of one: this wallet's own from before,
  // else the recommended one. A choice made here only for that gives way to the wallet's own once read.
  const previous = state.agent && state.agent.preset ? presetInput(state.agent.preset) : null;
  const auto = state.presetAuto !== null && state.presetAuto === chosenPreset();
  if (previous && (!chosenPreset() || auto)) {
    previous.checked = true;
    state.presetAuto = null;
  } else if (!chosenPreset()) {
    const pick = presetInput(RECOMMENDED_PRESET) || document.querySelector("input[name='preset']");
    if (pick) {
      pick.checked = true;
      state.presetAuto = pick.value;
    }
  }
  seedTuning();
  syncStart();

  renderAgent();
  renderMarket();
  renderFunds();
  renderGuards();
  $("wallet-chip").hidden = !connected || state.demo; // the example has no wallet: its chip says "Example"
  if (connected) setText($("wallet-chip"), shortAddress(state.eth));

  // Access
  $("manage").hidden = !(existing || state.revoked || state.chainRevokeOffer);
  const manageNote = state.revoked
    ? `Access revoked${state.revokedMs ? ` at ${clockTime(state.revokedMs)}` : ""}. The agent can no longer trade for this wallet. Your money stays in your agent's account until you withdraw it.`
    : existing
      ? ""
      : "We cannot check this wallet right now. You can still remove trading access on Injective.";
  $("manage-state").hidden = !manageNote;
  $("manage-state").textContent = manageNote;
  $("revoke-btn").hidden = !existing || state.revoked || state.revokeAsk;
  $("revoke-confirm").hidden = !existing || state.revoked || !state.revokeAsk;
  renderRevokedPosition();
  renderApply();
  renderGuidedSetup();
  if (dashPublish) dashPublish.refresh();
  if (state.demo) lockDemo();
  if (chat) chat.sync();
  if (agentVoice) agentVoice.sync(); // the face follows the sign-in: shown, hidden, first loaded
  if (rounds) rounds.sync();
  syncLive();
}

const REVOKED_POSITION_NOTE = {
  open: "Your trade is still open. Close it first: once access is removed, we cannot close it.",
  openNoGrant: "Your trade is still open, with its stop-loss. We can no longer close it for you.",
  unread: "We could not check for an open trade. If you have one, close it first.",
  unreadNoGrant: "We could not check for an open trade. If you have one, we can no longer close it.",
  closed: "Your trade is closed.",
  flat: "There is no open trade.",
};

function renderRevokedPosition() {
  const found = state.revokedPosition;
  const noGrant = state.grantRemoved ? "NoGrant" : "";
  const key = found === true ? `open${noGrant}` : found === null ? `unread${noGrant}` : found;
  const closable = state.revoked && (found === true || found === null) && !state.grantRemoved;
  const note = $("revoke-position");
  note.hidden = !state.revoked || found === false;
  if (!note.hidden) setText(note, REVOKED_POSITION_NOTE[key]);
  $("revoked-close-btn").hidden = !closable || state.revokedCloseAsk;
  $("revoked-close-confirm").hidden = !closable || !state.revokedCloseAsk;
  $("revoke-chain-btn").hidden = state.grantRemoved;
  // After a revoke, signing in to start over is not the page's main step: the trade and the access are.
  $("prove-btn").classList.toggle("primary", !state.revoked);
  $("connect-btn").classList.toggle("primary", !state.revoked);
  // While the trade can still be closed, closing it is the main step; removing the access comes after.
  $("revoked-close-btn").classList.toggle("primary", closable);
  $("revoke-chain-btn").classList.toggle("primary", !closable);
  const kept = state.revokedAgent && found === true ? state.revokedAgent : null;
  const trade = $("revoke-trade");
  trade.hidden = !kept;
  if (kept) {
    const pnl = known(kept.position.unrealized_pnl_usd) ? ` About ${signedMoney(kept.position.unrealized_pnl_usd)} if closed then, before fees.` : "";
    setText(trade, `${positionLine(kept.position)}, read at ${clockTime(kept.readMs)}.${pnl}`);
  }
  const ask = $("revoked-close-ask");
  ask.hidden = !kept;
  if (kept) setText(ask, closeQuestion(kept, kept.position));
  // While something can still be closed, removing the grant is not the one step left.
  $("revoke-once").hidden = state.grantRemoved || closable;
  if (state.revoked) setText($("revoke-once"), "One step left. Remove its trading access on Injective.");
}

async function refreshStatus() {
  if (!state.session) return;
  const status = await api.status(state.eth, state.session);
  state.userStatus = status.user_status;
  state.balance = Number(status.balance_usd);
  state.grantOk = status.grant_ok;
  state.grantExpiresMs = status.grant_expires_ms;
  state.available = status.available_usd;
  state.voiceAllowed = status.voice !== false; // HALO_VOICE_WALLETS: the team's wallets hear and speak with the agents
  state.equityRead = true;
  $("sub-usdc").textContent = formatUsdc(status.balance_usd);
  render();
}

async function refreshWalletBalance() {
  if (!state.inj) return;
  const address = state.inj;
  try {
    const amount = await fetchBankBalance(state.rest, address, state.config.market.quote_denom);
    if (address !== state.inj) return;
    state.walletUsdc = Number(fromBaseUnits(amount, USDC_DECIMALS));
    $("wallet-usdc").textContent = formatUsdc(state.walletUsdc);
  } catch {
    if (address !== state.inj) return;
    state.walletUsdc = null;
    $("wallet-usdc").textContent = "Could not read";
  }
  renderGuidedSetup();
  if (bring) bring.update();
}

function isSessionEnd(error) {
  return error instanceof ApiError && error.code === "SESSION_REQUIRED";
}

function sessionEnded() {
  state.sessionLost = !$("agent").hidden;
  if (bring) bring.update();
  // "Sign in again" is on the overview; any other page would be left empty, with no way on.
  if (state.sessionLost && state.view !== "overview") {
    state.view = "overview";
    window.history.replaceState(null, "", "#overview");
  }
  clearSession();
  clearPoll();
  if (chat) chat.reset();
  state.heard = undefined; // the next agent read sets the mark again, saying nothing
  Object.assign(state, { agent: null, agentReadFailed: false, equityRead: false, available: null, closing: false, telegramLink: null });
  render();
}

// `readStatus` is off only when the caller has just read /onboard/status itself.
async function refreshAgent({ readStatus = true } = {}) {
  if (!state.session) return;
  const { eth, session } = state;
  state.agentTicket += 1;
  const ticket = state.agentTicket;
  const current = () => ticket === state.agentTicket && state.session === session;
  if (readStatus) {
    try {
      await refreshStatus();
      state.equityRead = true;
    } catch (error) {
      if (!current()) return;
      if (isSessionEnd(error)) {
        sessionEnded();
        return;
      }
      state.equityRead = false; // Shown as unread, never as a zero balance.
    }
  } else {
    state.equityRead = true;
  }
  if (!current() || !walletExists()) return;
  let agent;
  try {
    agent = await api.agent(eth, session);
  } catch (error) {
    if (!current()) return;
    if (isSessionEnd(error)) {
      sessionEnded();
      return;
    }
    state.agentReadFailed = true;
    render();
    return;
  }
  if (!current()) return;
  state.agent = agent;
  announceNew(agent);
  if (known(agent.now_ms)) state.clockOffsetMs = Number(agent.now_ms) - Date.now();
  state.agentReadFailed = false;
  state.agentReadMs = Date.now();
  state.userStatus = agent.status;
  render();
  refreshCandles();
  checkChain();
}

// Market data, so it can fail without saying anything about the agent. The last good read stays.
async function refreshCandles() {
  if (state.demo && !state.demoLive) return;
  const source = state.candleSource;
  const sets = state.candleSetsBySource[source];
  // The hourly candles are kept fresh whatever length is shown: the day's change is read from them.
  const lengths = state.chartInterval === "1h" ? ["1h"] : [state.chartInterval, "1h"];
  const due = lengths.filter((name) => Date.now() - (state.candlesRead[`${source}:${name}`] || 0) >= CANDLES_POLL_MS);
  if (!due.length) return;
  for (const name of due) state.candlesRead[`${source}:${name}`] = Date.now();
  const bodies = await Promise.all(due.map((name) => getCandles(name, source === "injective" ? "injective" : "").catch(() => null)));
  let read = false;
  bodies.forEach((body, index) => {
    if (!body || !Array.isArray(body.candles)) return;
    read = true;
    // An empty answer keeps the last good chart.
    if (!sets[due[index]] || body.candles.length) sets[due[index]] = body;
    applyLiveBar(source, due[index]); // read up to 30 s ago: the live bar is newer
  });
  if (read && state.agent) render();
}

// ---- The live bar: one socket while a page with the price is open and the tab is visible.
let live = null;
let liveFrame = 0;
let demoTimer = null;

function liveSource(name) {
  return name === "injective" ? "injective" : "";
}

// Puts the newest live bar into the candles last read, when it is the same bar or the next ones.
function applyLiveBar(name, interval) {
  const row = state.liveBars[`${name}:${interval}`];
  const body = state.candleSetsBySource[name] && state.candleSetsBySource[name][interval];
  if (!row || !body || !Array.isArray(body.candles)) return false;
  const rows = candleRows(body);
  const period = Number(body.period_ms) || INTERVALS[interval];
  const merged = mergeBar(rows, row, period);
  if (!merged) return false;
  body.candles = merged;
  // Bars missed while the socket was away come from the next read.
  if (rows.length && row[0] - rows[rows.length - 1][0] > period) delete state.candlesRead[`${name}:${interval}`];
  return true;
}

function onLiveBar(source, interval, row) {
  const name = source === "injective" ? "injective" : "binance";
  state.liveBars[`${name}:${interval}`] = row;
  if (applyLiveBar(name, interval)) scheduleLiveDraw();
  if (state.demoLive) demoMark(row[4]);
}

// The example on the real market values its made-up position at the live price, as a server would.
let demoMarkedMs = 0;
function demoMark(price) {
  const agent = state.agent;
  const position = agent && agent.position;
  if (!position || !Number.isFinite(price) || Date.now() - demoMarkedMs < DEMO_MARK_MS) return;
  demoMarkedMs = Date.now();
  const size = Number(position.loss_if_stopped_usd) / Math.abs(Number(position.entry_price) - Number(position.stop_price));
  const unrealized = (price - Number(position.entry_price)) * size * (position.side === "short" ? -1 : 1);
  position.unrealized_pnl_usd = unrealized;
  position.unrealized_r = unrealized / Number(position.loss_if_stopped_usd);
  const performance = agent.performance;
  const equity = Number(state.balance) + unrealized;
  performance.equity = equity.toFixed(2);
  performance.net_usd = (equity - Number(performance.start_equity)).toFixed(2);
  performance.points = [...performance.points.slice(0, -1), [Date.now(), equity]];
  render();
}

// The real market's hourly and 15-minute candles for the example, or null when our server has none
// in time: then it makes its own.
async function demoMarket() {
  const read = (length) => Promise.race([
    getCandles(length).catch(() => null),
    new Promise((resolve) => setTimeout(() => resolve(null), DEMO_MARKET_WAIT_MS)),
  ]);
  const [hourly, quarters] = await Promise.all([read("1h"), read("15m")]);
  if (!hourly || candleRows(hourly).length < 2) return null;
  const sets = { "1h": hourly };
  if (quarters && candleRows(quarters).length) sets["15m"] = quarters;
  return { hourly: candleRows(hourly), quarters: candleRows(quarters), sets };
}

function onLiveState(next) {
  state.liveState = next;
  if (next !== "live") state.liveBars = {}; // a bar kept from before a gap would undo a newer read
  renderLiveBadge();
  scheduleLiveDraw();
}

function renderLiveBadge() {
  ["chart-live", "now-live"].forEach((id) => {
    const badge = $(id);
    badge.dataset.state = state.liveState;
    badge.hidden = state.liveState === "off";
    setText(badge, state.liveState === "live" ? (state.demo && !state.demoLive ? "Simulated" : "Live") : "Reconnecting");
  });
}

function scheduleLiveDraw() {
  if (liveFrame) return;
  liveFrame = requestAnimationFrame(() => {
    liveFrame = 0;
    if (!state.agent || $("agent").hidden || state.sessionLost) return;
    renderPriceChart(state.agent);
    renderNowQuote();
  });
}

// The example moves its own last bar a little, so its chart behaves like the real one. Made up, like the rest.
function demoTicker(on) {
  if (!on) {
    if (!demoTimer) return;
    clearInterval(demoTimer);
    demoTimer = null;
    onLiveState("off");
    return;
  }
  if (demoTimer) return;
  onLiveState("live");
  demoTimer = setInterval(() => {
    const name = state.candleSource;
    const rows = candleRows(state.candleSetsBySource[name][state.chartInterval]);
    if (rows.length < 2) return;
    const [open, o, h, l, c, v] = rows[rows.length - 1];
    const close = Math.round(c * (1 + (Math.random() - 0.5) * 0.0008) * 10) / 10;
    const row = [open, o, Math.max(h, close), Math.min(l, close), close];
    if (Number.isFinite(v)) row.push(Math.round((v + Math.random() * 3) * 100) / 100);
    onLiveBar(liveSource(name), state.chartInterval, row);
  }, DEMO_TICK_MS);
}

function syncLive() {
  const want = Boolean(state.agent) && !$("agent").hidden && !state.sessionLost && document.visibilityState === "visible" && LIVE_VIEWS.includes(state.view);
  if (state.demo && !state.demoLive) {
    demoTicker(want);
    return;
  }
  if (!want) {
    if (live) live.stop();
    return;
  }
  if (!live) live = openLive({ onBar: onLiveBar, onState: onLiveState });
  live.watch(liveSource(state.candleSource), state.chartInterval);
}

function clearPoll() {
  clearTimeout(pollTimer);
  pollTimer = null;
}

function schedulePoll() {
  clearPoll();
  if (!state.session || !walletExists() || document.visibilityState !== "visible") return;
  pollTimer = setTimeout(pollAgent, AGENT_POLL_MS);
}

async function pollAgent() {
  clearPoll();
  await refreshAgent();
  schedulePoll();
}

function adoptAddress(eth) {
  const identity = identityFor(eth);
  watchWalletAccounts();
  if (state.eth !== eth) {
    state.walletUsdc = null;
    $("waiting-more").setAttribute("aria-expanded", "false");
    $("view-overview").classList.remove("waiting-expanded");
    $("setup-details").setAttribute("aria-expanded", "false");
    $("layout").classList.remove("setup-details-open");
  }
  state.eth = eth;
  state.identity = identity;
  state.inj = identity.inj;
  setText($("funds-feedback"), "");
  state.sub = identity.sub;
  bindText("eth", eth);
  bindText("inj", state.inj);
  bindText("sub", state.sub);
  render();
}

async function challengeFor(action, preset, tuning) {
  const info = await api.start(state.eth, action, preset, tuning);
  assertChallengeMatches(info, state.identity, window.location.host, action);
  return info;
}

async function onConnect() {
  showError("connect", "");
  const id = strategyFromQuery(location.search);
  if (!await chooseWallet(id ? `/?strategy=${id}` : "/")) return;
  setBusy(true);
  let connected = false;
  try {
    const eth = await connectWallet();
    adoptAddress(eth);
    connected = true;
  } catch (error) {
    showError("connect", message(error, COPY.WALLET_ERROR), undefined, error);
  } finally {
    setBusy(false);
  }
  // One tap: the sign-in request goes to the wallet as soon as it connects. "Sign in with wallet"
  // stays for a wallet that turned it down, or a page that came back connected but signed out.
  if (connected && !state.verified) await onProve();
}

async function signIn() {
  const info = await challengeFor("onboard");
  const signature = await personalSign(state.eth, info.message);
  const proof = await api.verify(state.eth, signature, walletAppName());
  Object.assign(state, {
    session: proof.session, sessionExpires: proof.expires_ms, verified: true, userStatus: proof.user_status,
    chainRevokeOffer: false, sessionLost: false,
  });
  saveSession();
}

// A returning wallet that revoked with a position open can still close it, until the grant is gone.
async function readRevokedPosition() {
  if (state.userStatus !== "revoked" || !state.session || state.revoked) return;
  let agent;
  try {
    agent = await api.agent(state.eth, state.session);
  } catch (error) {
    if (isSessionEnd(error)) return;
    agent = { position: null, position_unavailable: true };
  }
  if (!agent.position && !agent.position_unavailable) return;
  keepForRevoked(agent);
  state.revoked = true;
  state.revokedPosition = agent.position ? true : null;
  state.grantRemoved = !state.grantOk;
  showChainRevoke(true);
  render();
}

async function onProve() {
  showError("connect", "");
  setBusy(true);
  setText($("prove-btn"), "Waiting for your wallet…");
  try {
    await signIn();
    showError($("agent"), "");
    if (!state.revoked) $("revoke-followup").hidden = true;
    await refreshStatus();
    await refreshWalletBalance();
    await refreshAgent({ readStatus: false });
    await readRevokedPosition();
    schedulePoll();
  } catch (error) {
    showError(state.sessionLost ? $("agent") : "connect", message(error, COPY.WALLET_ERROR), undefined, error);
    // The server may be the problem, not the wallet. A user who cannot sign in can still end the grant.
    if ((error instanceof ApiError && error.code !== "BAD_SIGNATURE") || error instanceof GuardError) {
      state.chainRevokeOffer = true;
      render();
      showChainRevoke(false);
    }
  } finally {
    setText($("prove-btn"), "Sign in with wallet");
    setBusy(false);
  }
}

// Sign one Injective transaction with the wallet and wait until it lands in a block.
async function sendTx(msgs, gas) {
  const { checked, eth, inj, rest } = state;
  await ensureEvmChain(checked.evmChainId);
  let account;
  let height;
  let baseFee;
  try {
    [account, height, baseFee] = await Promise.all([fetchAccount(rest, inj), fetchLatestHeight(rest), fetchBaseFee(rest)]);
  } catch {
    throw new WalletError("LCD_ERROR");
  }
  if (!account) throw new WalletError(state.config && state.config.fee_payer ? "NO_CHAIN_ACCOUNT_PAID" : "NO_CHAIN_ACCOUNT");

  const fee = feeFor(gas, baseFee);
  const timeoutHeight = height + TIMEOUT_BLOCKS;
  const typed = (withFee) => buildTypedData({
    msgs,
    chainId: checked.chainId,
    evmChainId: checked.evmChainId,
    accountNumber: account.accountNumber,
    sequence: account.sequence,
    timeoutHeight,
    fee: withFee,
  });
  // Where the site pays the fee (gas.py), it signs the typed data as the payer before the wallet is
  // asked, so a refusal costs no prompt: the wallet then pays from its own INJ, as before.
  let typedData = typed(fee);
  let feePayer = null;
  let feePayerSig = null;
  const payer = state.config && state.config.fee_payer && state.session ? state.config.fee_payer : null;
  if (payer) {
    const offered = typed({ ...fee, feePayer: payer });
    try {
      feePayerSig = (await api.gas(eth, state.session, offered)).signature;
      feePayer = payer;
      typedData = offered;
    } catch (error) {
      if (!(error instanceof ApiError)) throw error;
      console.warn("the site did not pay this fee:", error.code);
    }
  }
  const signature = await signTypedData(eth, typedData);
  const txRaw = await assembleTx({
    msgs,
    chainId: checked.chainId,
    evmChainId: checked.evmChainId,
    accountNumber: account.accountNumber,
    sequence: account.sequence,
    timeoutHeight,
    fee,
    typedData,
    signature,
    accountPubKeyBase64: account.pubKey && account.pubKey.key ? account.pubKey.key : null,
    feePayer,
    feePayerSig,
  });
  return broadcast(rest, txRaw);
}

// Returns null when there is no session to read status with (it ended while the page was open).
async function pollStatus(until) {
  if (!state.session) return null;
  for (let i = 0; i < STATUS_POLLS; i += 1) {
    await refreshStatus();
    if (until()) return true;
    await new Promise((resolve) => setTimeout(resolve, STATUS_POLL_MS));
  }
  return false;
}

function amountFromInput() {
  return depositBase($("amount-input").value);
}

// A deposit's amount in base units, checked against the account's limits.
function depositBase(raw) {
  const base = toBaseUnits(raw, USDC_DECIMALS);
  if (base === null) throw new WalletError("AMOUNT_INVALID");
  if (base === 0n) throw new WalletError("AMOUNT_ZERO");
  const after = Number(fromBaseUnits(base, USDC_DECIMALS)) + state.balance;
  if (after > Number(state.config.max_deposit_usd)) throw new WalletError("AMOUNT_OVER");
  if (after < Number(state.config.min_deposit_usd)) throw new WalletError("AMOUNT_BELOW_MIN");
  return base;
}

async function onDeposit() {
  showError("deposit", "");
  showNote("deposit", "");
  try {
    const landed = await depositUsd($("amount-input").value);
    $("amount-input").value = "";
    if (landed === false) showError("deposit", "The deposit was sent but your balance has not updated yet. Wait a moment and reload.");
    if (landed === null) showNote("deposit", "Deposit confirmed on chain. Reload and sign in again to see your new balance.");
  } catch (error) {
    showError("deposit", txMessage(error), undefined, error);
  }
}

/** Deposits this many USDC from the wallet on Injective into the trading account, signed by the
 * wallet. Resolves with whether the balance showed it (null: confirmed, not yet read); throws as the
 * wallet or the chain refused. The Deposit button and the chat's card both come here. */
async function depositUsd(raw) {
  setBusy(true);
  try {
    const amount = depositBase(raw);
    const before = state.balance;
    const msg = buildDepositMsg({
      injAddress: state.inj,
      subaccountId: state.sub,
      denom: state.config.market.quote_denom,
      amount: amount.toString(),
    });
    await sendTx(msg, GAS_DEPOSIT);
    const landed = await pollStatus(() => state.balance > before);
    await refreshWalletBalance();
    return landed;
  } finally {
    setBusy(false);
  }
}

// An amount to withdraw in base units, checked against what can be taken out now.
function withdrawBase(raw) {
  const base = toBaseUnits(raw, USDC_DECIMALS);
  if (base === null) throw new WalletError("AMOUNT_INVALID");
  if (base === 0n) throw new WalletError("AMOUNT_ZERO");
  if (state.equityRead && known(state.available) && base > toBaseUnits(sixDecimals(state.available), USDC_DECIMALS)) throw new WalletError("WITHDRAW_OVER");
  return base;
}

function sixDecimals(text) {
  const [whole, fraction = ""] = String(text).split(".");
  return fraction ? `${whole}.${fraction.slice(0, USDC_DECIMALS)}` : whole;
}

function openWithdraw() {
  state.withdrawOpen = true;
  $("withdraw-done").hidden = true;
  render();
  $("withdraw-amount").focus();
}

function fillWithdrawMax() {
  showError($("funds"), "");
  $("withdraw-amount").value = sixDecimals(state.available);
}

// From the trading account to this wallet on Injective, signed by the wallet and broadcast straight to
// the chain. The sender, the subaccount and so where it goes come from this wallet, worked out here: no
// server value reaches them, the chat's card included. Resolves with what was sent once it is in a block.
async function withdrawUsd(raw) {
  const base = withdrawBase(raw);
  const msg = buildWithdrawMsg({
    injAddress: state.inj,
    subaccountId: state.sub,
    denom: state.config.market.quote_denom,
    amount: base.toString(),
  });
  const tx = await sendTx(msg, GAS_WITHDRAW);
  return { sent: Number(fromBaseUnits(base, USDC_DECIMALS)), txHash: tx && tx.txHash };
}

// After a withdrawal: the account read again until it shows less, and the wallet's own balance.
async function afterWithdraw(before) {
  // A start refused for holding too much: with the excess out, Start is the main step again.
  if (state.overLimit) {
    showError("strategy", "");
    showStartWithdraw(null);
  }
  render();
  await pollStatus(() => Number(state.available) < before);
  await refreshWalletBalance();
}

// What happened and where it went: what was sent, the transaction, the wallet's balance on Injective
// once read, and the address an exchange asks for when the owner moves it on from there.
function withdrawnNote(sent, txHash) {
  const box = node("div", "withdrawn");
  const title = node("p", "withdraw-done-title", `Sent ${money(sent)} to your wallet.`);
  const where = node("p", "withdraw-done-text", `It goes to ${shortAddress(state.eth)} on Injective and shows there in a few seconds. `);
  const url = explorerUrl(txHash);
  if (url) {
    const link = node("a", "", "View on Injective");
    link.href = url;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    where.append(link);
  }
  const held = node("p", "withdraw-done-text withdraw-held");
  held.hidden = true;
  const next = node("p", "withdraw-done-text withdraw-next", "To send it on to an exchange, pick the Injective network there and use this address: ");
  const address = node("code", "withdraw-address", state.inj || "");
  next.append(address);
  if (navigator.clipboard && state.inj) {
    const copy = node("button", "inline withdraw-copy", "Copy");
    copy.type = "button";
    copy.addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText(state.inj);
        setText(copy, "Copied");
      } catch {
        setText(copy, "Could not copy");
      }
    });
    next.append(" ", copy);
  }
  box.append(title, where, held, next);
  return {
    box,
    // The wallet's USDC on Injective, once read after the withdrawal: left out when it could not be.
    held: () => {
      held.hidden = !known(state.walletUsdc);
      if (!held.hidden) setText(held, `Your wallet now holds ${money(state.walletUsdc)} on Injective.`);
    },
  };
}

function showWithdrawn(sent, txHash) {
  const done = $("withdraw-done");
  const note = withdrawnNote(sent, txHash);
  done.replaceChildren(note.box);
  done.hidden = false;
  return note;
}

async function onWithdraw() {
  showError($("funds"), "");
  $("withdraw-done").hidden = true;
  setBusy(true);
  try {
    const before = Number(state.available);
    const { sent, txHash } = await withdrawUsd($("withdraw-amount").value);
    $("withdraw-amount").value = "";
    // Said where it stays: the form folds, and what was sent, where to and its transaction remain.
    state.withdrawOpen = false;
    const note = showWithdrawn(sent, txHash);
    await afterWithdraw(before);
    note.held();
  } catch (error) {
    showError($("funds"), txMessage(error), undefined, error);
  } finally {
    setBusy(false);
    render();
  }
}

// The chat's card for a withdrawal (the assistant's propose_withdraw): the amount it named, or all that
// can be taken out now, in a field the owner can change. Signed like the Withdraw button's, and it goes
// to this wallet only: the card carries an amount, never an address.
function withdrawCard(wanted) {
  if (state.demo || !state.inj || !state.sub) return null;
  const card = node("section", "bring-card withdraw-card");
  card.setAttribute("aria-label", "Withdrawal to your wallet");
  const title = node("h3", "bring-card-title", "Withdraw to your wallet");
  const to = node("p", "bring-card-note", `To your wallet ${shortAddress(state.eth)}.`);
  const caution = node("p", "bring-card-note withdraw-card-caution");
  const field = node("div", "field");
  const id = `withdraw-card-${Math.random().toString(36).slice(2, 8)}`;
  const label = node("label", "", "Amount");
  label.htmlFor = id;
  const suffix = node("div", "field-suffix");
  const input = node("input");
  input.id = id;
  input.type = "text";
  input.inputMode = "decimal";
  input.autocomplete = "off";
  const max = node("button", "", "Max");
  max.type = "button";
  suffix.append(input, max);
  field.append(label, suffix);
  const failure = node("p", "bring-card-error");
  failure.setAttribute("role", "alert");
  failure.hidden = true;
  const actions = node("div", "proposal-actions");
  const sign = node("button", "primary", "Sign withdrawal");
  sign.type = "button";
  actions.append(sign);
  const result = node("div", "withdraw-card-result");
  result.setAttribute("role", "status");
  card.append(title, to, caution, field, failure, actions, result);

  const all = () => (state.equityRead && known(state.available) ? sixDecimals(state.available) : "");
  input.value = wanted && wanted.usd && Number(wanted.usd) > 0 ? String(Number(wanted.usd)) : all(); // "12", as typed
  const paint = () => {
    // Said only when it limits what can go now: an open trade holds part of the money.
    const free = all();
    const line = positionOpenKnown() ? (free ? `A trade is open, so up to ${money(free)} is free now.` : "A trade is open. Its money is free once it closes.") : "";
    caution.hidden = !line;
    setText(caution, line);
    max.hidden = !all();
  };
  paint();
  max.addEventListener("click", () => {
    failure.hidden = true;
    input.value = all();
  });
  input.addEventListener("input", () => {
    failure.hidden = true;
  });
  sign.addEventListener("click", async () => {
    failure.hidden = true;
    sign.disabled = true;
    setText(sign, "Waiting for your wallet");
    setBusy(true);
    try {
      const before = Number(state.available);
      const { sent, txHash } = await withdrawUsd(input.value);
      const note = withdrawnNote(sent, txHash);
      field.hidden = true;
      actions.hidden = true;
      caution.hidden = true;
      result.replaceChildren(note.box);
      await afterWithdraw(before);
      note.held();
    } catch (error) {
      failure.hidden = false;
      setText(failure, txMessage(error));
      sign.disabled = false;
      setText(sign, "Sign withdrawal");
      paint();
    } finally {
      setBusy(false);
      render();
    }
  });
  return card;
}

function txMessage(error) {
  if (error instanceof WalletError || error instanceof GuardError) return COPY[error.code] || COPY.WALLET_ERROR;
  if (error instanceof ApiError) return COPY[error.code] || COPY.WALLET_ERROR;
  return COPY.TX_FAILED;
}

async function onGrant() {
  showError("grant", "");
  showNote("grant", "");
  setBusy(true);
  try {
    const { checked } = state;
    const msgs = buildGrantMsgs({
      granter: state.inj,
      grantee: checked.grantee,
      subaccountId: state.sub,
      marketId: checked.marketId,
      grants: checked.grants,
      expiresUnix: grantExpiryUnix(Date.now(), checked.ttlSeconds),
    });
    await sendTx(msgs, GAS_GRANT);
    const landed = await pollStatus(() => state.grantOk);
    if (landed === false) showError("grant", "Trading access was sent but Injective does not show it yet. Wait a moment and reload.");
    if (landed === null) showNote("grant", "Trading access confirmed.");
  } catch (error) {
    showError("grant", txMessage(error), undefined, error);
  } finally {
    setBusy(false);
  }
}

function lockPresets(locked) {
  document.querySelectorAll("input[name='preset']").forEach((input) => {
    input.disabled = locked;
  });
  lockTune(locked);
}

// The preset and its settings are in the signed text, so a signature is good for that choice alone.
// The choice stays open during the wallet prompt, and a change made there asks for a new signature.
async function signResume() {
  for (;;) {
    const preset = chosenPreset();
    const tuning = chosenTuning();
    const chosen = stable(tuning);
    const info = await challengeFor("resume", preset, tuning);
    lockPresets(false);
    const signature = await personalSign(state.eth, info.message);
    lockPresets(true);
    if (chosenPreset() === preset && stable(chosenTuning()) === chosen) return { preset, tuning, signature };
  }
}

async function onStart() {
  if (!chosenPreset() || !state.config.agent_available) return;
  showError("strategy", "");
  showStartWithdraw(null);
  setBusy(true);
  try {
    if (!hasStartedBefore()) {
      // Creates the wallet `paused`. Nothing trades until the signature below.
      const created = await api.complete(state.eth, state.session);
      state.userStatus = created.status;
      Object.assign(state, { revoked: false, revokedPosition: false, revokedCloseAsk: false, grantRemoved: false }); // A wallet returning after revoke is back.
      $("revoke-followup").hidden = true;
      render();
    }
    const { preset, tuning, signature } = await signResume();
    const wasRunning = isRunning(); // a change of settings on a running agent is not a start
    const result = await api.resume(state.eth, signature, preset, tuning);
    state.userStatus = result.status;
    state.setupOpen = null;
    await refreshAgent();
    $("agent-status").focus();
    // The moment it starts, the agent says so on the chat button's bubble. Its first look at the market
    // runs straight away on the server (wake_reason "first"). The chat keeps only what the server said.
    if (!wasRunning && result.status === "active") agentVoice?.hello("I'm on! I'll take my first look at the market in a moment.");
  } catch (error) {
    if (isSessionEnd(error)) {
      sessionEnded(); // Step 4 folds away with the session, so the message goes where the action is.
      showError("connect", COPY.SESSION_REQUIRED);
    } else {
      const over = overLimit(error);
      showError("strategy", over ? `Your agent's account holds ${money(over.balance)}. The agent can start with up to ${money(over.limit)}. Withdraw ${money(over.excess)} to continue.` : actionMessage(error), over ? "caution" : undefined);
      showStartWithdraw(over);
    }
  } finally {
    setBusy(false);
    schedulePoll();
  }
}

// A start refused for holding too much says how much too much, from the server's own answer.
function overLimit(error) {
  if (!(error instanceof ApiError) || (error.code !== "OVER_MAX_DEPOSIT" && error.code !== "OVER_CAP")) return null;
  const limit = Number(String(error.limit || "").split("=")[1]);
  const balance = Number(error.extra && error.extra.balance_usd);
  if (!Number.isFinite(limit) || !Number.isFinite(balance) || balance <= limit) return null;
  return { limit, balance, excess: Math.ceil((balance - limit) * 100) / 100 };
}

// And offers that withdrawal right there: the form below, filled in.
function showStartWithdraw(over) {
  const button = $("start-withdraw");
  button.hidden = !over;
  state.overLimit = Boolean(over);
  button.classList.toggle("primary", Boolean(over));
  syncStart();
  if (!over) return;
  setText(button, `Withdraw ${money(over.excess)}`);
  button.onclick = () => {
    openWithdraw();
    $("withdraw-amount").value = over.excess.toFixed(2);
    $("withdraw-form").scrollIntoView({ block: "nearest" });
  };
}

// A wallet with a strategy row is past /onboard/complete. Any other wallet goes through it.
function hasStartedBefore() {
  return Boolean(state.agent && state.agent.preset);
}

// ---------------------------------------------------------------------------------------- apply
// Opened from a strategy's page (/?strategy=<id>): its rules go into step 4 with this wallet's own
// limits. A wallet whose agent has started applies it here, signing the same message Start signs.

async function readIncoming() {
  const id = strategyFromQuery(window.location.search);
  const trial = new URLSearchParams(location.search).get("trial");
  if (trial) {
    state.incoming = readTrial(trial, state.config.presets) || { failed: "draft" };
  } else {
    if (!id) return;
    try {
      state.incoming = await getStrategy(id);
    } catch (error) {
      state.incoming = { failed: error instanceof ApiError && error.code === "NOT_FOUND" ? "gone" : "unread" };
    }
  }
  loadIncoming();
  render();
}

/** The tuning this wallet would run the incoming strategy with: its rules, the wallet's limits. */
function incomingTuning() {
  const { incoming } = state;
  const spec = incoming && incoming.preset ? tuningSpec(incoming.preset) : null;
  if (!spec) return null;
  if (incoming.privateOwner && (!state.verified || incoming.privateOwner.toLowerCase() !== state.eth?.toLowerCase())) return null;
  const own = state.agent && state.agent.tuning ? state.agent.tuning : state.tuning[chosenPreset()] || null;
  return sanitize(spec, withOwnLimits(incoming.rules, own, spec.defaults));
}

// Step 4 shows the strategy chosen, whichever way the wallet then starts: loaded once with the
// preset's limits, and once more with the wallet's own when its agent's settings arrive after that.
function loadIncoming() {
  const { incoming } = state;
  if (!incoming || !incoming.preset || incoming.retired_ms) return;
  const own = Boolean(state.agent && state.agent.tuning);
  if (state.incomingLoaded === "own" || (state.incomingLoaded === "default" && !own)) return;
  const tuning = incomingTuning();
  const input = document.querySelector(`input[name='preset'][value="${CSS.escape(incoming.preset)}"]`);
  if (!tuning || !input) return;
  input.checked = true;
  state.presetAuto = null;
  state.tuning[incoming.preset] = tuning;
  state.incomingLoaded = own ? "own" : "default";
  state.tuneKey = "";
}

function dismissIncoming() {
  state.incoming = null;
  const url = new URL(window.location.href);
  if (url.searchParams.has("trial")) forgetTrial(url.searchParams.get("trial"));
  url.searchParams.delete("trial");
  url.searchParams.delete("strategy");
  window.history.replaceState(null, "", `${url.pathname}${url.search}${url.hash}`);
  render();
}

function renderApply() {
  const { incoming } = state;
  const card = $("apply-card");
  card.hidden = !incoming || state.demo;
  if (card.hidden) return;
  const go = $("apply-go");
  const note = $("apply-note");
  setText($("apply-title"), incoming.privateOwner || incoming.failed === "draft" ? "Your private test" : "Apply a strategy");
  if (incoming.failed === "draft") {
    setText($("apply-link"), "Find a strategy");
    $("apply-link").href = "/strategies";
    setText($("apply-by"), "");
    $("apply-changes").replaceChildren();
    setText(note, "This draft belongs to its original wallet tab. Open it there or make a new version.");
    go.hidden = true;
    $("apply-caution").hidden = true;
    return;
  }
  if (incoming.failed) {
    setText($("apply-link"), incoming.failed === "gone" ? "That strategy is not here" : "The strategy could not be read");
    $("apply-link").href = "/strategies";
    setText($("apply-by"), "");
    $("apply-changes").replaceChildren();
    setText(note, incoming.failed === "gone" ? "The link may be mistyped, or it was taken down." : "Reload this page in a minute to try again.");
    go.hidden = true;
    $("apply-caution").hidden = true;
    return;
  }
  setText($("apply-link"), incoming.name);
  $("apply-link").href = incoming.path;
  setText($("apply-by"), incoming.privateOwner ? "Your edited rules · Unpublished" : `By ${shortAddress(incoming.author)}, made from ${incoming.preset_name}`);
  // What makes it this strategy, as chips: what it changed from where it came from.
  const own = incoming.from_parent || incoming.changes || [];
  const key = JSON.stringify(own);
  if ($("apply-changes").dataset.key !== key) {
    $("apply-changes").dataset.key = key;
    $("apply-changes").replaceChildren(...own.map((change) => node("li", "chip", incoming.privateOwner ? change.chip : chipOf(change))));
  }
  loadIncoming();
  const started = state.verified && hasStartedBefore();
  const wrongWallet = incoming.privateOwner && state.eth && incoming.privateOwner.toLowerCase() !== state.eth.toLowerCase();
  const runningTrial = incoming.privateOwner && isRunning() && state.agent?.preset === incoming.preset &&
    stable(state.agent.tuning) === stable(incomingTuning());
  const applied = state.incomingApplied === incoming.id || runningTrial;
  go.hidden = Boolean(wrongWallet || incoming.retired_ms) || !started || applied;
  setText(go, isRunning() ? "Switch my agent to it" : "Start my agent with it");
  go.disabled = state.busy || !state.config.agent_available;
  $("apply-caution").hidden = go.hidden;
  let text;
  if (wrongWallet) text = "Reconnect the wallet that prepared this test.";
  else if (incoming.retired_ms) text = "Its author took it down. It is no longer offered to apply.";
  else if (applied) text = "Your agent now runs it, with your own limits.";
  else if (!state.verified) text = "Sign in with your wallet below. Your own limits stay as they are.";
  else if (started) text = "Your limits stay as they are: only the rules change. Your wallet asks you to sign the new settings.";
  else text = "It is loaded into Choose a strategy below, with your own limits. Finish the steps, then Start agent signs it.";
  setText(note, text);
}

async function applyIncoming() {
  const { incoming } = state;
  const tuning = incomingTuning();
  if (!incoming || !tuning || !hasStartedBefore()) return;
  $("apply-error").hidden = true;
  setBusy(true);
  try {
    const info = await challengeFor("resume", incoming.preset, tuning);
    const signature = await personalSign(state.eth, info.message);
    const result = await api.resume(state.eth, signature, incoming.preset, tuning);
    state.userStatus = result.status;
    state.tuning[incoming.preset] = tuning; // the editor shows what now runs
    document.querySelectorAll("input[name='preset']").forEach((input) => {
      if (input.value === incoming.preset) input.checked = true;
    });
    state.incomingApplied = incoming.id;
    await refreshAgent();
  } catch (error) {
    if (isSessionEnd(error)) {
      sessionEnded();
      showError("connect", COPY.SESSION_REQUIRED);
    } else {
      setText($("apply-error"), actionMessage(error));
      $("apply-error").hidden = false;
    }
  } finally {
    setBusy(false);
    schedulePoll();
  }
}

// ---------------------------------------------------------------------------------------- chat
// The owner asks their agent about its state and for changes to its settings. The agent proposes;
// a change is applied only by the wallet signing the same message Start signs.

/** The chat is for a wallet whose agent has started, signed in, with the model configured. */
function chatAvailable() {
  if (state.demo) return true;
  const { config } = state;
  return Boolean(
    config && config.agent_available && state.session && walletExists() && hasStarted() && !state.revoked && !state.sessionLost && state.agent !== null,
  );
}

// A reply that says the chat acted (HALO_CHAT_ACTS) is followed by a fresh read of the account, so
// the dashboard shows the position, the settings or the stop the reply speaks of.
async function sendChat(text) {
  const view = requestedView(text);
  if (view) {
    if (state.chartExpanded) setExpanded(false);
    showView(view);
    render();
    chat.revealView();
    agentVoice?.compact();
    window.scrollTo(0, 0);
    const lang = /[가-힣]/u.test(text) ? "ko" : "en";
    const fallback = { reply: lang === "ko" ? "여기서 볼 수 있어요." : "Here you go.", emotion: "neutral" };
    const voice = agentVoice?.request();
    if (!state.demo && voice?.speak) {
      try {
        return await api.voiceChat(state.eth, state.session, text, { ...voice, lang, opened_view: view });
      } catch (error) {
        if (isSessionEnd(error)) throw error;
        // The page is already open, even when its spoken acknowledgement is unavailable.
      }
    }
    return fallback;
  }
  if (!state.demo) {
    const body = await api.voiceChat(state.eth, state.session, text, agentVoice ? agentVoice.request() : {});
    if (Array.isArray(body.acted) && body.acted.length) refreshAgent().catch(() => {});
    return body;
  }
  const { agent } = state;
  const answer = state.demoChat.demoAnswer(text, { agent, spec: tuningSpec(agent.preset), name: presetName(agent.preset), mark: marketNow(), now: Date.now() });
  await new Promise((resolve) => setTimeout(resolve, DEMO_REPLY_MS));
  if (answer.acted && answer.acted.length) {
    if (answer.balance) {
      state.balance = Number(state.balance) + answer.balance;
      state.available = (Number(state.available) + answer.balance).toFixed(2);
    }
    state.userStatus = agent.status;
    render();
  }
  return { ...answer, notice: false };
}

// The settings are in the text the wallet shows. A message without the proposed line is never signed.
async function applyProposal(proposal) {
  if (state.demo) {
    state.demoChat.demoApply(state.agent, proposal, tuningSpec(proposal.preset));
    render();
    return;
  }
  setBusy(true);
  try {
    const info = await challengeFor("resume", proposal.preset, proposal.tuning);
    if (typeof info.message !== "string" || !proposal.summary || !info.message.includes(proposal.summary)) throw new GuardError("CHALLENGE_REFUSED");
    const signature = await personalSign(state.eth, info.message);
    const result = await api.resume(state.eth, signature, proposal.preset, proposal.tuning);
    state.userStatus = result.status;
    const spec = tuningSpec(proposal.preset);
    if (spec) state.tuning[proposal.preset] = sanitize(spec, proposal.tuning); // the editor shows what now runs
    document.querySelectorAll("input[name='preset']").forEach((input) => {
      if (input.value === proposal.preset) input.checked = true;
    });
    state.setupOpen = null;
    await refreshAgent();
  } finally {
    setBusy(false);
    schedulePoll();
  }
}

function chatError(error, forCard) {
  if (forCard) return actionMessage(error);
  if (error instanceof ApiError && (error.code === "RATE_LIMITED" || error.code === "NETWORK")) return COPY[error.code];
  return COPY.CHAT_FAILED;
}

function chatSessionEnded(error) {
  if (!isSessionEnd(error)) return false;
  sessionEnded();
  showError("connect", COPY.SESSION_REQUIRED);
  return true;
}

function bindChat() {
  chat = createChat({
    available: chatAvailable,
    demo: () => state.demo,
    busy: () => state.busy,
    running: isRunning,
    status: () => statusParts().map((part) => part.text).join(" "),
    spec: tuningSpec,
    presetName,
    current: () => (state.agent ? { preset: state.agent.preset, tuning: state.agent.tuning } : null),
    send: sendChat,
    history: () => api.chatHistory(state.eth, state.session),
    apply: applyProposal,
    bringCard,
    withdrawCard,
    explain: chatError,
    ended: chatSessionEnded,
    spoke: (body, el) => agentVoice?.spoke(body, el),
    abilities: abilitiesText,
    opened: (asked) => agentVoice?.opened(asked),
    closed: () => agentVoice?.closed(),
    asking: () => agentVoice?.asking(),
    emptyText: () => agentVoice?.intro() ?? null,
    conversation: (count) => agentVoice?.conversation(count),
    holding: () => Boolean(state.agent && state.agent.position),
  });
  agentVoice = createAgentVoice({
    request: call,
    session: () => (state.session && state.eth && !state.demo ? { eth: state.eth, session: state.session } : null),
    // The signed-in wallet even on the example account: with HALO_VOICE_WALLETS only the team's hear and speak there.
    who: () => (state.session && state.eth ? { eth_address: state.eth, session: state.session } : null),
    demo: () => state.demo,
    heard: (text) => chat.submit(text),
    busy: () => state.busy,
    say: (text) => chat.say(text),
    tourState: exampleState,
    changed: () => chat.sync(),
    doing: agentDoing,
  });
}

// The rule the owner gave the agent in the chat, while it lasts: what it trades by now.
function renderRule(agent) {
  const rule = agent && agent.guidance && Number(agent.guidance.until_ms) > Date.now() + (state.clockOffsetMs || 0) ? agent.guidance : null;
  $("agent-rule").hidden = !rule;
  if (!rule) return;
  setText($("agent-rule-text"), `“${rule.text}”`);
  setText($("agent-rule-until"), `until ${decisionTime(Number(rule.until_ms))}`); // with its day when that is not today
}

// The agent's answer to "What can you do?", in its own voice. It says what the grant and the server
// allow (docs/GRANTS.md, the chat assistant's rules), so keep it in step with them. The example says it too, as the
// way an owner's agent works.
function abilitiesText() {
  const ticker = state.config && state.config.market ? state.config.market.ticker : "one market";
  if (state.demo || (state.config && state.config.chat_acts)) {
    return [
      "Tell me and I do it, at once: open a long or a short, close the position, stop or start again, change my settings, or keep a rule for my trading such as “sit out until the CPI”.",
      `I trade only ${ticker}, sized inside your limits, and every position gets a stop-loss on Injective.`,
      "I read your account, my own trades and the market, and I tell you here when I open or close something on my own.",
      "The one thing I can't do is withdraw or move your funds: my access has no such permission.",
      ...(!state.demo && state.config && state.config.bridge ? ["To bring funds from another chain, ask me: I put a card here with the cost, and your wallet signs it."] : []),
    ].join("\n\n");
  }
  const reads = "I read your account, my own trades and the market.";
  return [
    state.demo ? `Your own agent works just like me. ${reads}` : reads,
    `On Injective I can do two things, and only on ${ticker}: place an order and cancel one, always with a stop-loss and inside the limits you signed.`,
    "I can't withdraw, send or move your funds, and I can't change my own settings: a change I suggest applies only when you sign it with your wallet.",
    ...(state.config && state.config.bridge ? ["Ask me to bring funds from another chain and I put a card here with the cost: your wallet signs the transfer, and then the deposit."] : []),
    "I keep a note only when you ask me to. Stop agent and Close position on the dashboard are yours.",
  ].join("\n\n"); // the chat keeps line breaks: one short paragraph each
}

// What the example account's tour talks about: the side it holds and how its last trade ended.
function exampleState() {
  const agent = state.agent || {};
  const closed = (agent.trades || []).filter((trade) => known(trade.closed_ms)).sort((a, b) => b.closed_ms - a.closed_ms);
  return { side: agent.position ? agent.position.side : null, last: closed[0] ? closed[0].close_reason : null };
}

// What the agent says without being asked, with its voice and Announce on: each new decision, and
// new breaking news. The first read only sets the mark, so opening the page says nothing.
function announceNew(agent) {
  const decision = (agent.decisions || []).find((one) => one.code !== "NO_CHANGE");
  const decidedMs = decision ? Number(decision.created_ms) || 0 : 0;
  const flash = agent.market && Array.isArray(agent.market.flash) && agent.market.flash[0] ? String(agent.market.flash[0].title || "") : "";
  const first = state.heard === undefined;
  const heard = state.heard || { decidedMs, flash };
  state.heard = { decidedMs: Math.max(heard.decidedMs, decidedMs), flash: flash || heard.flash };
  if (!first && state.config && state.config.chat_acts && chat) {
    // What the agent did on its own comes into the chat as its own line (written by the server).
    const marker = `${(agent.trades || []).length}:${agent.position ? agent.position.opened_ms : ""}`;
    if (state.chatMarker !== undefined && marker !== state.chatMarker) chat.pull();
    state.chatMarker = marker;
  } else if (first) {
    state.chatMarker = `${(agent.trades || []).length}:${agent.position ? agent.position.opened_ms : ""}`;
  }
  if (first || !agentVoice) return;
  if (decidedMs > heard.decidedMs) agentVoice.announce("decision");
  if (flash && flash !== heard.flash) agentVoice.announce("flash");
}

function askClose() {
  showError($("agent"), "");
  state.closing = true;
  render();
  $("close-no").focus(); // The safe answer is the one under the keyboard.
}

// What closing now would do, in the words of the trade: what is sold or bought back, at about what
// price, what the trade would end at, and that the agent itself keeps going.
function closeQuestion(agent, position) {
  const verb = position.side === "short" ? "Buys back" : "Sells";
  const parts = [`${verb} ${quantity(position.quantity)} ${asset()} at about ${quotePrice(positionMark(position))}.`];
  if (known(position.unrealized_pnl_usd)) parts.push(`This trade would end at about ${signedMoney(position.unrealized_pnl_usd)}, before fees.`);
  if (isRunning() && !agent.halted_by_operator) parts.push("The agent keeps running and may trade again later.");
  return parts.join(" ");
}

// From the alarm above any page: the close is asked on the page with the position, the Chart page
// or else the Overview.
function closeFromAlarm() {
  if (state.view !== "overview" && state.view !== "chart") showView("overview");
  askClose();
  $("close-confirm").scrollIntoView({ block: "nearest" });
}

// "Try again" on figures that could not be refreshed: one read now, instead of at the next poll.
async function retryRead() {
  if (state.retrying) return;
  state.retrying = true;
  render();
  try {
    await refreshAgent();
  } finally {
    state.retrying = false;
    render();
  }
}

function keepPosition() {
  state.closing = false;
  render();
  $("close-btn").focus();
}

const CLOSE_RESULT = {
  failed: "The close failed on chain. The position is still open. Try again.",
  unknown: "The close was sent but is not confirmed yet. Check back in a minute.",
};

// A close the server could not answer for may still have gone out, so it is never called a failure.
function closeMessage(error) {
  return message(error, error instanceof ApiError ? CLOSE_RESULT.unknown : COPY.WALLET_ERROR);
}

async function confirmClose() {
  showError($("agent"), "");
  setBusy(true);
  try {
    const result = await api.agentClose(state.eth, state.session);
    state.closing = false;
    if (result.outcome !== "closed") showError($("agent"), CLOSE_RESULT[result.outcome] || CLOSE_RESULT.unknown);
    await refreshAgent();
  } catch (error) {
    if (isSessionEnd(error)) sessionEnded();
    else showError($("agent"), closeMessage(error));
    state.closing = false;
    render();
  } finally {
    setBusy(false);
  }
}

function agentActionFailed(error, where = $("agent")) {
  if (isSessionEnd(error)) {
    sessionEnded();
    return;
  }
  showError(where, actionMessage(error), undefined, error);
}

function assertTelegramUrl(raw) {
  let url;
  try {
    url = new URL(raw);
  } catch {
    throw new ApiError("BAD_LINK", null, {});
  }
  if (url.protocol !== "https:" || url.hostname !== "t.me") throw new ApiError("BAD_LINK", null, {});
}

async function connectTelegram() {
  showError($("agent-telegram"), "");
  setBusy(true);
  try {
    const info = await challengeFor("telegram");
    const signature = await personalSign(state.eth, info.message);
    const link = await api.telegramLink(state.eth, signature);
    assertTelegramUrl(link.url);
    state.telegramLink = { url: link.url, expiresMs: link.expires_ms };
    const anchor = $("telegram-open");
    anchor.href = link.url;
    render();
    // A wallet prompt usually outlasts the click that allows a new tab, and a browser would block
    // the attempt with a warning. Then the visible link is the way on, opened by a real click.
    if (navigator.userActivation && navigator.userActivation.isActive) anchor.click();
  } catch (error) {
    agentActionFailed(error, $("agent-telegram"));
    if (error instanceof ApiError && error.code === "TELEGRAM_ALREADY_LINKED") await refreshAgent();
  } finally {
    setBusy(false);
  }
}

async function shareRecord(isPublic) {
  showError($("agent-record"), "");
  setBusy(true);
  try {
    await api.recordPublish(state.eth, state.session, isPublic);
    await refreshAgent();
  } catch (error) {
    agentActionFailed(error, $("agent-record"));
  } finally {
    setBusy(false);
  }
}

async function disconnectTelegram() {
  showError($("agent-telegram"), "");
  setBusy(true);
  try {
    await api.telegramUnlink(state.eth, state.session);
    state.telegramLink = null;
    await refreshAgent();
  } catch (error) {
    agentActionFailed(error, $("agent-telegram"));
  } finally {
    setBusy(false);
  }
}

function revokeFailed(error) {
  showError($("manage"), actionMessage(error), undefined, error);
  // A server failure must not stand between the user and ending the grant.
  if (error instanceof ApiError || error instanceof GuardError) showChainRevoke(false);
}

// Asked before any signature, because the wallet prompt covers the page.
async function askRevoke() {
  showError($("manage"), "");
  setBusy(true);
  let info;
  try {
    info = await challengeFor("revoke");
  } catch (error) {
    revokeFailed(error);
    setBusy(false);
    return;
  }
  setBusy(false);
  // `position_open` comes from the server's own records. The panel's read of the chain counts too.
  if (info.position_open === true || Boolean(state.agent && state.agent.position)) {
    state.revokeAsk = true;
    render();
    $("revoke-no").focus();
    return;
  }
  await manageAction("revoke");
}

function keepAccess() {
  state.revokeAsk = false;
  render();
  $("revoke-btn").focus();
}

async function manageAction(action) {
  const scope = action === "pause" ? $("agent") : $("manage");
  showError(scope, "");
  setBusy(true);
  try {
    const info = await challengeFor(action);
    const signature = await personalSign(state.eth, info.message);
    const result = await api[action](state.eth, signature);
    state.userStatus = result.status;
    if (action === "revoke") {
      keepForRevoked(state.agent);
      state.revoked = true;
      state.revokedMs = Date.now();
      state.chainRevokeOffer = false;
      // The agent is gone, and anything further needs a fresh ownership proof.
      clearSession();
      clearPoll();
      Object.assign(state, {
        grantOk: false, agent: null, agentReadFailed: false, equityRead: false, available: null, sessionLost: false, closing: false, telegramLink: null, revokeAsk: false, setupOpen: null,
        revokedPosition: result.position_open ?? null, revokedCloseAsk: false, grantRemoved: false,
      });
      showChainRevoke(true);
    }
    render();
    if (action === "pause") {
      await refreshAgent();
      $("agent-status").focus();
    }
  } catch (error) {
    state.revokeAsk = false;
    if (action === "revoke") revokeFailed(error);
    else showError(scope, actionMessage(error), undefined, error);
    render();
  } finally {
    setBusy(false);
  }
}

// Revoking ends the session, so the next reads cannot happen: the trade and the balance as last read
// stay on the page, with their time, instead of disappearing.
function keepForRevoked(agent) {
  state.revokedAgent = agent && agent.position ? { ...agent, readMs: state.agentReadMs || Date.now() } : null;
  if (state.equityRead && known(state.available)) {
    state.lastAvailable = state.available;
    state.lastAvailableMs = state.agentReadMs || Date.now();
  }
}

function askRevokedClose() {
  showError($("manage"), "");
  state.revokedCloseAsk = true;
  render();
  $("revoked-close-no").focus();
}

function keepRevokedPosition() {
  state.revokedCloseAsk = false;
  render();
  $("revoked-close-btn").focus();
}

// Revoke ended the session, so this signs in first. The close itself needs no more than that.
async function confirmRevokedClose() {
  showError($("manage"), "");
  setBusy(true);
  try {
    if (!state.session) {
      await signIn();
      await refreshStatus().catch(() => {}); // Only the steps above use this. It must not hold up a close.
    }
    const result = await api.agentClose(state.eth, state.session);
    if (result.outcome === "closed") state.revokedPosition = "closed";
    else showError($("manage"), CLOSE_RESULT[result.outcome] || CLOSE_RESULT.unknown);
  } catch (error) {
    if (error instanceof ApiError && error.code === "NO_POSITION") {
      state.revokedPosition = "flat";
    } else if (isSessionEnd(error)) {
      clearSession();
      showError($("manage"), COPY.CLOSE_SIGN_IN);
    } else {
      showError($("manage"), closeMessage(error));
    }
  } finally {
    state.revokedCloseAsk = false;
    render();
    setBusy(false);
  }
}

function showChainRevoke(serverDone) {
  $("revoke-followup").hidden = false;
  $("revoke-chain-note").hidden = true;
  if (!serverDone) $("revoke-once").textContent = "We did not confirm the revoke, so we may still trade for this wallet. Remove trading access on Injective to be sure.";
}

async function onRevokeChain() {
  const note = $("revoke-chain-note");
  showError($("manage"), "");
  setBusy(true);
  try {
    const { checked } = state;
    const msgs = buildRevokeMsgs({ granter: state.inj, grantee: checked.grantee, grants: checked.grants });
    const tx = await sendTx(msgs, GAS_REVOKE);
    note.hidden = false;
    const url = explorerUrl(tx.txHash);
    note.replaceChildren("Its trading access on Injective is removed too. ");
    if (url) {
      const link = node("a", "", "View on Injective");
      link.href = url;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      note.append(link);
    }
    state.grantRemoved = true;
    render();
  } catch (error) {
    showError($("manage"), txMessage(error), undefined, error);
  } finally {
    setBusy(false);
  }
}

function renderConfig() {
  const { config, checked } = state;
  // The example is no network at all: it says "Example", never "Test network", on every site.
  const isTest = config.network !== "mainnet" && !state.demo;
  $("network-note").textContent = state.demo ? "Example" : isTest ? "Test network" : "Injective mainnet";
  $("network-note").dataset.net = state.demo ? "example" : isTest ? "testnet" : "mainnet";
  $("network-note").hidden = false;
  $("testnet-note").hidden = !isTest;
  const ticker = config.market.ticker;
  bindText("ticker", ticker);
  bindText("asset", ticker.split("/")[0]);
  bindText("max-deposit", config.max_deposit_usd);
  bindText("min-deposit", config.min_deposit_usd);
  bindText("grantee", checked.grantee);
  bindText("host", config.public_host);
  $("market-id").textContent = checked.marketId;
  const days = Math.round(checked.ttlSeconds / 86400);
  $("grant-expiry").textContent = `${formatDate(Date.now() + checked.ttlSeconds * 1000)}, ${days} days after you sign`;
  setText($("grant-length"), `Lasts ${days} days. You can revoke it any time.`);
  renderAmountChips();
  renderPresets();
  const list = $("grant-list");
  list.replaceChildren(
    ...checked.grants.map((grant) => {
      const li = document.createElement("li");
      li.textContent = `${grant.permits}: ${grant.authz_type_url}`;
      return li;
    }),
  );
}

// A few amounts to tap instead of type, inside the deposit limit.
function renderAmountChips() {
  const low = Number(state.config.min_deposit_usd);
  const high = Number(state.config.max_deposit_usd);
  if (!(low > 0) || !(high >= low)) return;
  $("amount-input").placeholder = String(low);
  const amounts = [...new Set([low, 100, high])].filter((value) => value >= low && value <= high).sort((a, b) => a - b);
  $("amount-chips").replaceChildren(...amounts.map((value) => {
    const chip = node("button", "amount-chip", `${value} USDC`);
    chip.type = "button";
    chip.dataset.amount = String(value);
    chip.addEventListener("click", () => {
      $("amount-input").value = String(value);
      showError("deposit", "");
      $("amount-input").focus();
    });
    return chip;
  }));
}

function renderPresets() {
  const options = (state.config.presets || []).map((preset) => {
    const option = document.createElement("label");
    option.className = "preset";
    const input = document.createElement("input");
    input.type = "radio";
    input.name = "preset";
    input.value = preset.id;
    const name = document.createElement("span");
    name.className = "preset-name";
    name.textContent = preset.name;
    if (preset.id === RECOMMENDED_PRESET) name.append(" ", node("span", "preset-tag", "Recommended"));
    const summary = document.createElement("span");
    summary.className = "preset-summary";
    summary.textContent = preset.summary;
    // What it risks on a trade and what it aims for, so the three can be told apart by more than words.
    const odds = node("span", "preset-odds");
    odds.dataset.preset = preset.id;
    option.append(input, name, summary, odds);
    return option;
  });
  $("presets").append(...options);
}

function bindEvents() {
  $("test-funds").addEventListener("click", async (event) => {
    const copy = event.target.closest("[data-copy-funds]");
    if (!copy || !state.verified) return;
    const address = copy.dataset.copyFunds === "eth" ? state.eth : state.inj;
    try {
      await navigator.clipboard.writeText(address);
      setText($("funds-feedback"), "Address copied");
    } catch {
      setText($("funds-feedback"), address);
    }
  });
  $("funds-recheck").addEventListener("click", async () => {
    $("funds-recheck").disabled = true;
    await refreshWalletBalance();
    setText($("funds-feedback"), $("wallet-usdc").textContent);
    $("funds-recheck").disabled = false;
  });
  bindThemeToggle();
  anchorDefinitions();
  bindBacktests();
  bindPublish();
  bindBring();
  $("apply-go").addEventListener("click", applyIncoming);
  $("apply-dismiss").addEventListener("click", dismissIncoming);
  document.querySelectorAll("[data-toggle]").forEach((toggle) => {
    toggle.dataset.label = toggle.textContent;
    toggle.addEventListener("click", () => {
      const step = toggle.closest(".step");
      step.classList.toggle("open");
      toggle.textContent = step.classList.contains("open") ? "Hide" : toggle.dataset.label;
    });
  });
  $("connect-btn").addEventListener("click", onConnect);
  // The landing's one main button: to step 1, and the wallet's chooser straight away.
  $("hero-start").addEventListener("click", () => {
    stepEl("connect").scrollIntoView({ block: "center", behavior: "smooth" });
    const connect = $("connect-btn");
    if (!state.eth && !connect.hidden && !connect.disabled) onConnect();
  });
  $("prove-btn").addEventListener("click", onProve);
  $("amount-input").addEventListener("input", () => showError("deposit", ""));
  $("deposit-btn").addEventListener("click", onDeposit);
  $("grant-btn").addEventListener("click", onGrant);
  $("presets").addEventListener("change", () => {
    state.presetAuto = null; // the owner's own choice: kept over the wallet's earlier one
    syncStart();
  });
  $("tune-fields").addEventListener("change", onTune);
  $("tune-reset").addEventListener("click", resetTune);
  $("start-btn").addEventListener("click", onStart);
  $("stop-btn").addEventListener("click", () => manageAction("pause"));
  $("start-again-btn").addEventListener("click", openStart);
  $("access-bar-allow").addEventListener("click", openGrant);
  $("funds-bar-add").addEventListener("click", openDeposit);
  $("withdraw-open").addEventListener("click", openWithdraw);
  $("withdraw-max").addEventListener("click", fillWithdrawMax);
  $("withdraw-btn").addEventListener("click", onWithdraw);
  $("withdraw-cancel").addEventListener("click", () => {
    state.withdrawOpen = false;
    showError($("funds"), "");
    render();
    $("withdraw-open").focus();
  });
  $("withdraw-amount").addEventListener("input", () => showError($("funds"), ""));
  $("setup-toggle").addEventListener("click", toggleSetup);
  $("decisions-list").addEventListener("click", onFeedClick);
  document.querySelectorAll(".segmented button[data-interval]").forEach((button) => {
    button.addEventListener("click", () => setChartInterval(button.dataset.interval));
  });
  document.querySelectorAll(".chart-sources button").forEach((button) => {
    button.addEventListener("click", () => setCandleSource(button.dataset.source));
  });
  $("setup-details").addEventListener("click", () => {
    renderGuidedSetup();
    const open = $("layout").classList.toggle("setup-details-open");
    $("setup-details").setAttribute("aria-expanded", String(open));
  });
  $("waiting-more").addEventListener("click", () => {
    const open = $("view-overview").classList.toggle("waiting-expanded");
    $("waiting-more").setAttribute("aria-expanded", String(open));
  });
  $("chart-options").addEventListener("click", () => {
    const open = $("chart-pane").classList.toggle("options-open");
    $("chart-options").setAttribute("aria-expanded", String(open));
    if (!open) $("chart-indicators").open = false;
  });
  $("chart-zoom-in").addEventListener("click", () => chartView && chartView.zoom(ZOOM_STEP));
  $("chart-zoom-out").addEventListener("click", () => chartView && chartView.zoom(1 / ZOOM_STEP));
  $("chart-expand").addEventListener("click", () => setExpanded(!state.chartExpanded));
  document.querySelectorAll("#chart-indicators input[name=indicator]").forEach((box) => {
    box.checked = state.indicators.includes(box.value);
    box.addEventListener("change", setIndicators);
  });
  document.addEventListener("click", (event) => {
    const menu = $("chart-indicators");
    if (menu.open && !menu.contains(event.target)) menu.open = false;
  });
  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape") return;
    if ($("chart-indicators").open) $("chart-indicators").open = false;
    else if (state.chartExpanded) setExpanded(false);
  });
  if (window.ResizeObserver) new ResizeObserver(drawDashboard).observe($("agent"));
  $("trades-list").addEventListener("click", onTradesClick);
  $("decisions-more").addEventListener("click", () => {
    state.decisionRows += DECISION_ROWS;
    render();
  });
  $("close-btn").addEventListener("click", askClose);
  $("stop-alarm-close").addEventListener("click", closeFromAlarm);
  $("moment-open").addEventListener("click", openMoment);
  $("moment-dismiss").addEventListener("click", dismissMoment);
  $("stale-retry").addEventListener("click", retryRead);
  $("close-no").addEventListener("click", keepPosition);
  $("close-yes").addEventListener("click", confirmClose);
  $("telegram-connect").addEventListener("click", connectTelegram);
  $("telegram-disconnect").addEventListener("click", disconnectTelegram);
  $("record-share-on").addEventListener("click", () => shareRecord(true));
  $("record-share-off").addEventListener("click", () => shareRecord(false));
  $("agent-signin-btn").addEventListener("click", onProve);
  $("revoke-btn").addEventListener("click", askRevoke);
  $("revoke-yes").addEventListener("click", () => manageAction("revoke"));
  $("revoke-no").addEventListener("click", keepAccess);
  $("revoked-close-btn").addEventListener("click", askRevokedClose);
  $("revoked-close-no").addEventListener("click", keepRevokedPosition);
  $("revoked-close-yes").addEventListener("click", confirmRevokedClose);
  $("revoke-chain-btn").addEventListener("click", onRevokeChain);
  document.addEventListener("visibilitychange", () => {
    checkMarketReadiness();
    if (document.visibilityState === "visible") {
      pollAgent();
      if (state.verified && !hasStarted() && stepEl("deposit").dataset.state === "active") refreshWalletBalance();
    } else clearPoll();
    if (document.visibilityState === "visible" && state.demoLive) refreshCandles(); // bars missed while hidden
    syncLive();
  });
  window.addEventListener("hashchange", onViewChange);
  $("now-decisions-link").addEventListener("click", openDecisions);
}

let watchedProvider;
let accountsListener;
function watchWalletAccounts() {
  const provider = getProvider();
  if (provider === watchedProvider) return;
  watchedProvider?.removeListener?.("accountsChanged", accountsListener);
  watchedProvider = provider;
  accountsListener = (accounts) => {
    if (provider !== getProvider()) return;
    if (accounts[0] && accounts[0].toLowerCase() === (state.eth || "").toLowerCase()) return;
    resetWallet();
    if (accounts[0]) adoptAddress(accounts[0]);
  };
  provider.on?.("accountsChanged", accountsListener);
}

function resetWallet() {
  clearSession();
  clearPoll();
  if (chat) chat.reset();
  state.heard = undefined; // the next agent read sets the mark again, saying nothing
  Object.assign(state, {
    eth: null, identity: null, inj: null, sub: null, verified: false, userStatus: null, balance: 0, grantOk: false,
    grantExpiresMs: null, revoked: false, chainRevokeOffer: false, agent: null, agentReadFailed: false, equityRead: false,
    sessionLost: false, closing: false, telegramLink: null, revokeAsk: false, revokedPosition: false, revokedCloseAsk: false,
    grantRemoved: false, incomingLoaded: null, incomingApplied: null, setupOpen: null, decisionRows: DECISION_ROWS, available: null, withdrawOpen: false, tuning: {},
    revokedAgent: null, lastAvailable: null, lastAvailableMs: 0, overLimit: false,
  });
  $("revoke-followup").hidden = true;
  render();
}

async function restoreSession() {
  let saved;
  try {
    saved = JSON.parse(sessionStorage.getItem(SESSION_KEY) || "null");
  } catch {
    return;
  }
  if (!saved || !saved.eth || !saved.session || saved.expires <= Date.now()) return;
  try {
    await readyWallet(reownOptions(state.config));
    const accounts = await getProvider().request({ method: "eth_accounts" });
    if (!accounts[0] || accounts[0].toLowerCase() !== saved.eth.toLowerCase()) {
      clearSession();
      return;
    }
    adoptAddress(accounts[0]);
    state.session = saved.session;
    state.sessionExpires = saved.expires;
    state.verified = true;
    await refreshStatus();
    await refreshWalletBalance();
    await refreshAgent({ readStatus: false });
    await readRevokedPosition();
    schedulePoll();
  } catch {
    clearSession();
    state.verified = false;
    render();
  }
}

// Nothing here reaches our server or a wallet: the page draws made-up data and its buttons are off.
async function startDemo() {
  const [{ demoData }, demoChat, market] = await Promise.all([import("./demo.js"), import("./chat-demo.js"), demoMarket()]);
  const now = Date.now();
  const data = demoData(now, market);
  Object.assign(state, {
    demoChat,
    demo: true, demoLive: data.real, config: data.config, checked: data.checked, eth: data.eth, verified: true, userStatus: "active",
    balance: data.balance, available: data.available, grantOk: true, equityRead: true, agent: data.agent, agentReadMs: now,
    candleSetsBySource: { binance: data.candleSets, injective: data.injectiveSets }, demoBacktest: data.backtest,
  });
  if (data.real) Object.keys(data.candleSets).forEach((length) => { state.candlesRead[`binance:${length}`] = now; });
  state.candleSets = state.candleSetsBySource[state.candleSource];
  setText($("demo-banner-text"), data.real
    ? "Example account on the real market. Prices are live; trades, results and headlines are made up. No trade is real."
    : "Example account. Every number and headline is made up; no trade is real.");
  setText($("demo-banner-short"), data.real ? "Example account. Live prices, made-up trades." : "Example account. Every number is made up.");
  $("demo-banner").hidden = false;
  renderConfig();
  render();
}

// After every render, so a redraw can never bring back what the example must not offer.
function lockDemo() {
  ["setup", "funds", "manage", "agent-telegram", "agent-record"].forEach((id) => {
    $(id).hidden = true;
  });
  $("account-demo").hidden = false;
  ["stop-btn", "close-btn", "stop-alarm-close"].forEach((id) => {
    $(id).disabled = true;
    $(id).title = "Not available in the example";
  });
}

function refusePage(text) {
  document.querySelector(".steps").querySelectorAll("button").forEach((button) => {
    button.disabled = true;
  });
  showError("connect", text);
}

async function init() {
  bindEvents();
  bindChat();
  if (window.location.pathname === DEMO_PATH) {
    await startDemo();
    if (new URLSearchParams(location.search).get("chat") === "claw") chat.open("", true);
    return;
  }
  try {
    state.config = await getConfig();
    useWalletPolicy(state.config); // before a tab connected before looks for its wallet
    mountWalletWait();
  } catch (error) {
    refusePage(message(error, "The server is not available right now. Reload this page in a minute."));
    return;
  }
  try {
    state.checked = verifyServerConfig(state.config);
  } catch (error) {
    refusePage(message(error, COPY.CONFIG_REFUSED));
    return;
  }
  const network = state.config.network === "mainnet" ? Network.Mainnet : Network.Testnet;
  state.rest = getNetworkEndpoints(network).rest;
  checkMarketReadiness();
  loadExplorePortrait();
  renderConfig();
  rounds = mountRounds();
  render();
  rounds.start();
  await Promise.all([readIncoming(), restoreSession()]);
}

// The hourly round card. It reads the wallet from the page and signs through it; picks need only its token.
let rounds = null;

function mountRounds() {
  return createRounds({
    root: $("rounds"),
    api,
    context: () => ({
      config: state.config,
      eth: state.eth,
      verified: state.verified,
      userStatus: state.userStatus,
      // Ready to join: the wallet is on the server already, or its deposit and trading access are done.
      ready: state.userStatus === "paused" || (balanceOk() && state.grantOk),
      voice: state.session ? state.voiceAllowed === true : false,
      markNow: () => marketNow(), // the price on screen now: Battle Mio's live score

      who: state.session && state.eth ? { eth_address: state.eth, session: state.session } : null,
    }),
    sign: async (action) => {
      const info = await challengeFor(action);
      return personalSign(state.eth, info.message);
    },
    ensureWallet: async () => {
      if (state.userStatus === "active" || state.userStatus === "paused") return;
      const created = await api.complete(state.eth, state.session);
      state.userStatus = created.status;
    },
    changed: () => render(),
    describe: (error) => actionMessage(error),
  });
}

init();

async function loadExplorePortrait() {
  try {
    const response = await fetch("/img/characters.json");
    if (!response.ok) return;
    const { characters } = await response.json();
    const icon = characters?.find((character) => character.id === "claw")?.icon;
    if (icon?.startsWith("/img/claw/")) {
      for (const face of [$("explore-portrait"), $("waiting-portrait")]) {
        face.onload = () => { face.hidden = false; };
        face.src = icon;
      }
    }
  } catch { /* The strategy link also works with just its market icon. */ }
}
