// "Bring USDC from another chain": what the block in the deposit step says and decides, apart from
// the page and the wallet so it can be tested alone. The server checks every one of these again.

const AMOUNT = /^[0-9]{1,12}(\.[0-9]{1,18})?$/;

// A source the wallet could bring from, as /bridge/sources lists it. Most are dollar tokens; a chain's
// own coin (ETH) says what one is worth and how much of it the network fee needs.
const priceOf = (source) => (source.coin ? Number(source.usd_price) : 1);

/** What an amount of the source is worth in dollars. */
export const worthOf = (source, amount) => Number(amount) * priceOf(source);

// What of it can be brought: a token whole, a coin less what is left for the network fee. Null when not read.
const spendable = (source) => (source.balance === null ? null : Math.max(0, Number(source.balance) - (source.coin ? Number(source.gas_reserve) : 0)));
const held = (source) => (source.balance === null ? -1 : worthOf(source, spendable(source)));
// The smallest transfer in dollars: the source's own, or its quick route's when that is chosen.
const leastOf = (source, fast) => Number(fast && source.fast ? source.fast.min_usd : source.min_usd);

/** Whether the source holds enough for its smallest transfer. One that was not read might: that is not known. */
export const canBring = (source, fast = false) => held(source) >= leastOf(source, fast);

/** The source to offer first: the dollar token holding the most among those that can bring; failing
 * that, a coin that can. When nothing here can, the dollar token holding the most, so a wallet with
 * only a network fee's worth of a coin is not pointed at the coin. With nothing anywhere, the first listed. */
export function pickSource(sources) {
  if (!sources || sources.length === 0) return null;
  const most = (list) => list.reduce((best, source) => (held(source) > held(best) ? source : best), list[0]);
  const dollars = sources.filter((source) => !source.coin);
  for (const list of [dollars.filter((source) => canBring(source)), sources.filter((source) => canBring(source)), dollars]) {
    if (list.length) return most(list);
  }
  return most(sources);
}

export const sourceKey = (source) => `${source.chain_id}:${source.token}`;

/** "37.25 available", "none here", or that it could not be read. */
export function holdingWords(source) {
  if (source.balance === null) return "balance not read";
  return Number(source.balance) > 0 ? `${trim(source.balance)} available` : "none here";
}

/** Two decimals at most for reading (six under one), cut rather than rounded: never more than there
 * is, so 49.999668 that arrived reads 49.99, not the 50 a deposit minimum would take it for. The exact
 * figure stays in the quote. */
export function trim(amount) {
  const number = Number(amount);
  if (!Number.isFinite(number)) return String(amount);
  const places = Math.abs(number) < 1 ? 6 : 2;
  const scale = 10 ** places;
  return (Math.floor(number * scale + 1e-6) / scale).toLocaleString("en-US", { maximumFractionDigits: places });
}

/** Why this amount cannot be brought from this source, as a code, or null when it can. The limits
 * are in dollars: for a coin, what the amount is worth. `fast` is the source's quick route. */
export function amountProblem(source, text, fast = false) {
  const raw = String(text || "").trim();
  if (!AMOUNT.test(raw)) return "AMOUNT_INVALID";
  const [, fraction = ""] = raw.split(".");
  if (fraction.length > source.decimals) return "AMOUNT_INVALID";
  const amount = Number(raw);
  const worth = worthOf(source, amount);
  if (worth < leastOf(source, fast)) return "AMOUNT_BELOW_MIN";
  if (worth > Number(source.max_usd)) return "AMOUNT_OVER";
  if (source.balance !== null && amount > Number(source.balance)) return "AMOUNT_OVER_BALANCE";
  if (source.coin && source.balance !== null && amount > spendable(source) + 1e-12) return "AMOUNT_LEAVES_NO_GAS";
  return null;
}

const ROUTE_ROOM = 1.01; // a route keeps a little: bring that much more than is lacking, so what arrives is enough
const COIN_ROOM = 1.02; // a coin's price moves between this page reading it and the server valuing the amount
const COIN_PLACES = 6;

/** An amount to start from: what the wallet still lacks for the smallest deposit and a little over,
 * within what this source holds and the limits. Empty when the source holds too little for its own minimum. */
export function suggestAmount(source, lackingUsd, fast = false) {
  const least = leastOf(source, fast);
  const can = spendable(source);
  const most = Math.min(Number(source.max_usd), can === null ? Infinity : worthOf(source, can));
  if (most < least) return "";
  const wanted = Math.max(least, (Number(lackingUsd) || 0) * ROUTE_ROOM);
  if (!source.coin) return String(Math.min(Math.ceil(wanted * 100 - 1e-9) / 100, Math.floor(most * 100) / 100));
  // A coin: dollars turned into the coin at its price, with room for the price to move, and never past the limits.
  const price = priceOf(source);
  const scale = 10 ** COIN_PLACES;
  const amount = Math.min(Math.ceil((wanted * COIN_ROOM / price) * scale - 1e-9), Math.floor((most / COIN_ROOM / price) * scale)) / scale;
  if (worthOf(source, amount) < least) return "";
  return amount.toFixed(COIN_PLACES).replace(/\.?0+$/, "");
}

/** The amount of a source that is worth `usd` dollars: the figure itself for a dollar token, the coin at its price (six places). */
export function amountForUsd(source, usd) {
  const dollars = Number(usd);
  if (!source.coin) return String(Math.round(dollars * 100) / 100);
  return (Math.ceil((dollars / priceOf(source)) * 10 ** COIN_PLACES) / 10 ** COIN_PLACES).toFixed(COIN_PLACES).replace(/\.?0+$/, "");
}

export function etaWords(seconds) {
  if (seconds < 90) return `About ${Math.max(10, Math.round(seconds / 10) * 10)} seconds`;
  return `About ${Math.round(seconds / 60)} minutes`;
}

/** What it costs, in the quote's own figures: what the route keeps, and any flat fee on top. For a
 * coin the route also swaps it, and what is kept is counted against what the coin was worth. */
export function costWords(quote) {
  const kept = Number(quote.worth ?? quote.amount_in) - Number(quote.expected_out);
  // Two places, as everything else on the page: under a cent is said as that, not as six decimals.
  let first = kept > 0.000001 ? (kept < 0.01 ? `Less than 0.01 ${quote.symbol} kept by the route` : `About ${cents(kept)} ${quote.symbol} kept by the route`) : "Nothing kept by the route";
  if (quote.coin) first = kept > 0.005 ? `About ${trim(kept.toFixed(2))} dollars kept by the route and the swap` : "Almost nothing kept by the route and the swap";
  const parts = [first];
  if (quote.flat_fee) parts.push(`plus ${quote.flat_fee.amount} ${quote.flat_fee.symbol} from your wallet`);
  return parts.join(", ");
}

/** What arrives. A route that swaps on the way can come out a little under its estimate: then the least it may be is said too. */
export function receiveWords(quote) {
  const swaps = Number(quote.expected_out) - Number(quote.min_out) > 0.01;
  if (swaps) return `About ${trim(quote.expected_out)} USDC on Injective, at least ${trim(quote.min_out)}`;
  // Rounded down, never up: what is shown never says more arrives than does (49.999668 shows 49.99).
  const shown = centsDown(quote.expected_out);
  return Number(shown.replace(/,/g, "")) === Number(quote.expected_out) ? `${shown} USDC on Injective` : `About ${shown} USDC on Injective`;
}

// "50.50": exactly two places, with the thousands marked.
function cents(amount) {
  return Number(amount).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}

// The same, rounded down to the cent: for what arrives.
function centsDown(amount) {
  return cents(Math.floor(Number(amount) * 100 + 1e-6) / 100);
}

/** A whole number of dollars with its thousands marked ("10,000"); anything else as it came. */
function grouped(value) {
  const number = Number(value);
  return Number.isInteger(number) && number >= 1000 ? number.toLocaleString("en-US") : String(value);
}

/** The line under the amount: what one transfer may be, and what this route does to it. */
export function limitWords(source, fast = false) {
  const least = fast && source.fast ? source.fast.min_usd : source.min_usd;
  const most = grouped(source.max_usd);
  if (source.coin) return `From ${least} to ${most} dollars' worth of ${source.symbol} in one transfer. It is swapped to USDC on the way; the cost is shown before you send.`;
  const after = { debridge: " This route adds a flat fee, shown before you send.", lifi: " It is swapped to USDC on the way; the cost is shown before you send." }[source.provider] || "";
  return `From ${least} to ${most} ${source.symbol} in one transfer.${fast && source.fast ? " The quick way keeps a small share, shown before you send." : after}`;
}

/** When what arrives would still leave the wallet on Injective short of the smallest deposit
 * (`lackingUsd`, with what is there already counted): by how much, and what to bring instead. Empty when it is enough. */
export function shortWords(quote, lackingUsd) {
  const lack = Number(lackingUsd);
  const least = Number(quote.min_out);
  if (!(lack > 0) || !(least > 0) || least >= lack - 0.000001) return "";
  // The figure itself, as in "You receive": cut to cents, 19.999668 would read as 19.99 and hide how close it is.
  const gap = `About ${quote.coin ? trim(quote.expected_out) : quote.expected_out} USDC arrives, ${trim((lack - least).toFixed(6))} short of the smallest deposit.`;
  if (quote.coin) return `${gap} Bring a little more.`;
  // The route keeps about the same share of a bigger amount: scale up by it, with a little room, to the cent.
  const more = Math.ceil(Number(quote.amount_in) * (lack / least) * 1.002 * 100 - 1e-9) / 100;
  return `${gap} Bring ${trim(more)} ${quote.symbol} instead.`;
}

/** A send the wallet signed that the server has not taken yet. The funds are on their way regardless;
 * what is left is telling the server, and never sending it again. `final`: the server will not take
 * it (a day late, or its transaction is another transfer's), so nothing is left to do here. */
export function unreportedWords(chain, final = false) {
  if (final) return `Your transfer was sent on ${chain}, but the server can no longer follow it here. The funds went where that transaction sent them: open it on ${chain} to see.`;
  return `Your transfer was sent on ${chain}, but this page could not tell the server to follow it yet. Do not send it again: tell the server once more instead.`;
}

/** What the wallet will be asked, before it is asked. */
export function signWords(quote) {
  const approve = quote.steps.some((step) => step.kind === "approve");
  return approve ? `Your wallet will ask twice on ${quote.chain}: to allow it, then to send it.` : `Your wallet will ask once on ${quote.chain}.`;
}

/** Nothing here to bring: every source was read, and none holds its own minimum. An unread one might. */
export function nothingToBring(sources) {
  return Boolean(sources) && sources.length > 0 && sources.every((source) => source.balance !== null && !canBring(source));
}

const either = (names) => (names.length > 1 ? `${names.slice(0, -1).join(", ")} or ${names.at(-1)}` : names[0]);

/** What to do then, in one line. */
export function emptyWords(sources) {
  const chains = [...new Set(sources.map((source) => source.chain))];
  const tokens = [...new Set(sources.map((source) => source.symbol))];
  return `This wallet has no ${either(tokens)} to bring. Send some to it on ${either(chains)}, then check again.`;
}

const STEP_LABELS = ["Sent", "On its way to Injective", "Arrived"];

/** The three marks under a transfer: each done, current, or still to come. A failed one stops where it failed. */
export function progressOf(transfer) {
  const reached = { sent: 0, arriving: 1, arrived: 3, check: 1, failed: transfer.detail === "CANCELLED" ? 1 : 0 }[transfer.state] ?? 0;
  const stopped = transfer.state === "failed" || transfer.state === "check";
  return STEP_LABELS.map((label, index) => ({
    label,
    state: index < reached ? "done" : index === reached ? (stopped ? "stopped" : "now") : "todo",
  }));
}

const FAILED = {
  TX_MISMATCH: "That transaction is not the transfer this page prepared, so it is not followed here. Your funds are wherever that transaction put them.",
  SOURCE_REVERTED: "The transfer did not go through on the source chain. Nothing left your wallet except the network fee.",
  SOURCE_NOT_FOUND: "The source chain has no record of that transaction. If your wallet shows it as dropped, nothing was sent.",
  CANCELLED: "The route cancelled this order and returns the funds to your wallet on the source chain.",
};
const CHECK = {
  TIMED_OUT: "This is taking longer than it should. Your funds are not lost: they are with the route or back in your wallet. We have been told and are looking.",
  PROVIDER_ERROR: "The route reported a problem with this transfer. Your funds are not lost. We have been told and are looking.",
  ARRIVAL_MISMATCH: "The route says this arrived, but we could not see the full amount reach your wallet on Injective. We have been told and are looking.",
};

/** One sentence for where a transfer stands. */
export function transferWords(transfer) {
  const what = `${trim(transfer.amount_in)} ${transfer.symbol} from ${transfer.chain}`;
  if (transfer.state === "arrived") return `${trim(transfer.amount_out)} USDC arrived in your wallet on Injective.`;
  if (transfer.state === "failed") return FAILED[transfer.detail] || "This transfer did not go through.";
  if (transfer.state === "check") return CHECK[transfer.detail] || CHECK.TIMED_OUT;
  if (transfer.state === "arriving") return `${what} is on its way. You can close this page.`;
  return `${what}: waiting for ${transfer.chain} to confirm it.`;
}

export const settled = (transfer) => transfer.state === "arrived" || transfer.state === "failed";

const ERRORS = {
  AMOUNT_INVALID: "Enter an amount, like 25 or 25.50.",
  AMOUNT_OVER_BALANCE: "That is more than this wallet holds there.",
  AMOUNT_LEAVES_NO_GAS: "That leaves nothing in the wallet for the network fee.",
  SOURCE_UNKNOWN: "That source is not offered here.",
  ROUTE_UNAVAILABLE: "There is no route for that right now. Try another source, or again in a little while.",
  ROUTE_BUSY: "This route has been asked too often just now. Try again in a few minutes, or bring it from another source.",
  ROUTE_BUSY_FAST: "The quick way has been asked too often just now. Untick it to send the standard way, or try again in a few minutes.",
  ROUTE_REFUSED: "The route will not serve this wallet. That is its decision, not ours: try another source.",
  BRIDGE_UNAVAILABLE: "The route could not be reached, so nothing was prepared. Try again in a moment.",
  BRIDGE_OFF: "Bringing USDC from another chain is not available here right now.",
  TOO_MANY_OPEN: "Wait for the transfers already on their way before starting another.",
  DAILY_LIMIT: "This wallet has sent as many transfers as it may today. It can send more tomorrow (UTC).",
  QUOTE_EXPIRED: "That quote ran out. Ask for the cost again.",
  ALREADY_SENT: "That transfer was already sent.",
  TX_USED: "That transaction already belongs to another transfer.",
  RATE_LIMITED: "Too many requests. Wait a minute and try again.",
  SESSION_REQUIRED: "Your sign-in ran out. Connect your wallet again to go on.",
  NETWORK: "The server could not be reached. Check your connection and try again.",
  SEND_REJECTED: "You cancelled in your wallet. Nothing was sent.",
  SWITCH_REJECTED: "Your wallet did not switch to the source chain. Nothing was sent.",
  REQUEST_PENDING: "Your wallet already has a request open. Open it to answer.",
  NO_WALLET: "No wallet was found in this browser.",
  NOT_MINED: "The approval was not confirmed in time. Check your wallet, then try again.",
  APPROVAL_FAILED: "The approval did not go through. Nothing was sent.",
  NO_GAS: "",
};

/** A server's or the wallet's refusal, in a sentence. `limit` is the server's own figure ("min_usd=50"). */
export function errorWords(code, limit = null, source = null) {
  const figure = limit && limit.includes("=") ? limit.split("=")[1] : null;
  const unit = source ? (source.coin ? `dollars' worth of ${source.symbol}` : source.symbol) : "USD";
  if (code === "AMOUNT_BELOW_MIN") return `The least you can bring from ${source ? source.chain : "there"} is ${figure || (source && source.min_usd)} ${unit}.`;
  if (code === "AMOUNT_OVER") return `The most in one transfer is ${grouped(figure || (source && source.max_usd))} ${unit}.`;
  if (code === "AMOUNT_LEAVES_NO_GAS" && source) return `Leave at least ${source.gas_reserve} ${source.symbol} in the wallet for the network fee.`;
  if (code === "NO_GAS" && source) return `This wallet has no ${source.native} on ${source.chain} to pay that chain's network fee.`;
  if (code === "FEE_SHORT" && source) {
    return `This route needs about ${figure || "a little"} ${source.native} in your wallet on ${source.chain}: its flat fee and the network fee. Add ${source.native} there, then try again. Nothing was sent.`;
  }
  return ERRORS[code] || "That did not work. Nothing was sent. Try again.";
}

/** How long to wait before asking again where a transfer is: often at first, then less. */
export function pollDelay(sinceMs) {
  if (sinceMs < 60_000) return 4_000;
  if (sinceMs < 10 * 60_000) return 10_000;
  return 30_000;
}

/** Hex for a wallet's `chainId` fields. */
export const chainHex = (chainId) => `0x${Number(chainId).toString(16)}`;

/** What `wallet_addEthereumChain` needs for a chain the wallet has never seen. */
export function chainParams(source) {
  const { name, rpc, explorer, native } = source.wallet_chain;
  return { chainId: chainHex(source.chain_id), chainName: name, rpcUrls: [rpc], blockExplorerUrls: [explorer], nativeCurrency: { name: native, symbol: native, decimals: 18 } };
}
