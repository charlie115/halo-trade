// "Bring USDC from another chain": what the block decides and says before anything is signed.
import assert from "node:assert/strict";
import { test } from "node:test";

import {
  amountProblem, canBring, chainHex, chainParams, costWords, emptyWords, errorWords, etaWords, holdingWords, limitWords, nothingToBring, pickSource, pollDelay, progressOf,
  receiveWords, settled, shortWords, signWords, sourceKey, suggestAmount, transferWords, trim, unreportedWords, worthOf,
} from "../src/bring-model.js";

const source = (over = {}) => ({
  chain_id: 421614, chain: "Arbitrum Sepolia", symbol: "USDC", token: "0x75faf114eafb1bdbe2f0316df893fd58ce46aa4d", decimals: 6, provider: "circle",
  balance: "37.25", has_gas: true, native: "ETH", min_usd: "5", max_usd: "250",
  wallet_chain: { name: "Arbitrum Sepolia", rpc: "https://sepolia-rollup.arbitrum.io/rpc", explorer: "https://sepolia.arbiscan.io", native: "ETH" },
  ...over,
});

const quote = (over = {}) => ({
  id: "q1", provider: "circle", chain_id: 421614, chain: "Arbitrum Sepolia", symbol: "USDC", amount_in: "20", expected_out: "19.999668", min_out: "19.999668",
  flat_fee: null, eta_s: 20, expires_ms: 0, steps: [{ kind: "approve" }, { kind: "send" }], ...over,
});

const transfer = (over = {}) => ({
  id: "t1", state: "sent", detail: null, provider: "circle", chain: "Arbitrum Sepolia", symbol: "USDC", amount_in: "20", expected_out: "19.999668",
  amount_out: null, source_url: null, dest_url: null, ...over,
});

test("the source holding the most is offered first, and an unread balance never beats a known one", () => {
  const empty = source({ chain_id: 1, balance: "0" });
  const unread = source({ chain_id: 2, balance: null });
  const rich = source({ chain_id: 3, balance: "120.5" });
  assert.equal(pickSource([empty, unread, rich]), rich);
  assert.equal(pickSource([unread, empty]), empty);
  assert.equal(pickSource([unread]), unread);
  assert.equal(pickSource([]), null);
  assert.equal(sourceKey(rich), "3:0x75faf114eafb1bdbe2f0316df893fd58ce46aa4d");
  assert.deepEqual([holdingWords(rich), holdingWords(empty), holdingWords(unread)], ["120.5 available", "none here", "balance not read"]);
});

test("an amount is checked against the token, the limits and what the wallet holds", () => {
  const usdc = source();
  assert.equal(amountProblem(usdc, "20"), null);
  assert.equal(amountProblem(usdc, " 37.25 "), null);
  for (const bad of ["", "abc", "-5", "1e3", "20.", ".5", "20,5", "20.0000001"]) assert.equal(amountProblem(usdc, bad), "AMOUNT_INVALID", bad);
  assert.equal(amountProblem(usdc, "4.99"), "AMOUNT_BELOW_MIN");
  assert.equal(amountProblem(usdc, "250.01"), "AMOUNT_OVER");
  assert.equal(amountProblem(usdc, "37.26"), "AMOUNT_OVER_BALANCE");
  assert.equal(amountProblem(source({ balance: null }), "200"), null); // an unread balance stops nothing: the chain will
  assert.equal(amountProblem(source({ decimals: 18, balance: "100" }), "50.000000000000000001"), null);
});

test("the amount offered is what the wallet lacks, inside what the source holds and allows", () => {
  assert.equal(suggestAmount(source(), 50), "37.25"); // all it holds, when that is less than the lack
  assert.equal(suggestAmount(source({ balance: "400" }), 50), "50.5"); // a little over, for what the route keeps
  assert.equal(suggestAmount(source({ balance: "400" }), 12.345), "12.47"); // rounded up, never short
  assert.equal(suggestAmount(source({ balance: "400" }), 0), "5"); // nothing lacking: the least it may bring
  assert.equal(suggestAmount(source({ balance: "400" }), 900), "250");
  assert.equal(suggestAmount(source({ balance: "3" }), 50), ""); // under the source's own minimum
  assert.equal(suggestAmount(source({ balance: null }), 50), "50.5");
  assert.equal(suggestAmount(source({ balance: "37.259" }), 50), "37.25"); // never more than it holds
});

test("a quote says what it costs, how long it takes and what the wallet will ask", () => {
  assert.equal(costWords(quote()), "Less than 0.01 USDC kept by the route");
  assert.equal(costWords(quote({ amount_in: "20", expected_out: "20" })), "Nothing kept by the route");
  assert.equal(
    costWords(quote({ provider: "debridge", symbol: "USDT", amount_in: "50", expected_out: "49.783596", flat_fee: { amount: "0.005", symbol: "BNB" } })),
    "About 0.22 USDT kept by the route, plus 0.005 BNB from your wallet",
  );
  assert.deepEqual([etaWords(20), etaWords(1), etaWords(60), etaWords(1080)], ["About 20 seconds", "About 10 seconds", "About 60 seconds", "About 18 minutes"]);
  assert.equal(signWords(quote()), "Your wallet will ask twice on Arbitrum Sepolia: to allow it, then to send it.");
  assert.equal(signWords(quote({ steps: [{ kind: "send" }] })), "Your wallet will ask once on Arbitrum Sepolia.");
  // Cut, never rounded up: what arrived is never said to be more than it is.
  assert.deepEqual([trim("19.999668"), trim("0.000332"), trim("1234.5"), trim("50.11"), trim("0.9999999"), trim("x")], ["19.99", "0.000332", "1,234.5", "50.11", "0.999999", "x"]);
});

test("a transfer shows how far it got, and where it stopped", () => {
  const states = (item) => progressOf(item).map((step) => step.state);
  assert.deepEqual(progressOf(transfer()).map((step) => step.label), ["Sent", "On its way to Injective", "Arrived"]);
  assert.deepEqual(states(transfer()), ["now", "todo", "todo"]);
  assert.deepEqual(states(transfer({ state: "arriving" })), ["done", "now", "todo"]);
  assert.deepEqual(states(transfer({ state: "arrived" })), ["done", "done", "done"]);
  assert.deepEqual(states(transfer({ state: "check", detail: "TIMED_OUT" })), ["done", "stopped", "todo"]);
  assert.deepEqual(states(transfer({ state: "failed", detail: "SOURCE_REVERTED" })), ["stopped", "todo", "todo"]);
  assert.deepEqual(states(transfer({ state: "failed", detail: "CANCELLED" })), ["done", "stopped", "todo"]);
  assert.deepEqual([settled(transfer()), settled(transfer({ state: "arrived" })), settled(transfer({ state: "failed" })), settled(transfer({ state: "check" }))], [false, true, true, false]);
});

test("each state has one plain sentence, and none of them blames the wallet's funds on us", () => {
  assert.equal(transferWords(transfer()), "20 USDC from Arbitrum Sepolia: waiting for Arbitrum Sepolia to confirm it.");
  assert.equal(transferWords(transfer({ state: "arriving" })), "20 USDC from Arbitrum Sepolia is on its way. You can close this page.");
  assert.equal(transferWords(transfer({ state: "arrived", amount_out: "19.999668" })), "19.99 USDC arrived in your wallet on Injective.");
  assert.match(transferWords(transfer({ state: "failed", detail: "SOURCE_REVERTED" })), /Nothing left your wallet except the network fee/);
  assert.match(transferWords(transfer({ state: "failed", detail: "CANCELLED" })), /returns the funds to your wallet/);
  assert.equal(transferWords(transfer({ state: "failed", detail: "SOMETHING_NEW" })), "This transfer did not go through.");
  for (const detail of ["TIMED_OUT", "PROVIDER_ERROR", "ARRIVAL_MISMATCH", "SOMETHING_NEW"]) assert.match(transferWords(transfer({ state: "check", detail })), /looking/);
});

test("a refusal is said in a sentence, with the server's own figure where it gave one", () => {
  const bnb = source({ chain: "BNB Chain", symbol: "USDT", native: "BNB", min_usd: "50" });
  assert.equal(errorWords("AMOUNT_BELOW_MIN", "min_usd=50", bnb), "The least you can bring from BNB Chain is 50 USDT.");
  assert.equal(errorWords("AMOUNT_BELOW_MIN", null, bnb), "The least you can bring from BNB Chain is 50 USDT.");
  assert.equal(errorWords("AMOUNT_OVER", "max_usd=250", bnb), "The most in one transfer is 250 USDT.");
  assert.equal(errorWords("NO_GAS", null, bnb), "This wallet has no BNB on BNB Chain to pay that chain's network fee.");
  assert.equal(
    errorWords("FEE_SHORT", "need=0.005552", bnb),
    "This route needs about 0.005552 BNB in your wallet on BNB Chain: its flat fee and the network fee. Add BNB there, then try again. Nothing was sent.",
  );
  assert.match(errorWords("ROUTE_BUSY", null, bnb), /asked too often just now\. Try again in a few minutes/);
  assert.match(errorWords("ROUTE_BUSY_FAST", null, bnb), /Untick it to send the standard way/);
  assert.match(errorWords("ROUTE_REFUSED"), /its decision, not ours/);
  assert.match(errorWords("SEND_REJECTED"), /Nothing was sent/);
  assert.match(errorWords("NEVER_HEARD_OF_IT"), /Nothing was sent/);
});

test("a wallet with nothing on any source is told what to do, in one line", () => {
  const none = [source({ balance: "0" }), source({ chain_id: 84532, chain: "Base Sepolia", balance: "4.99" }), source({ chain_id: 56, chain: "BNB Chain", min_usd: "50", balance: "49" })];
  assert.equal(nothingToBring(none), true);
  assert.equal(emptyWords(none), "This wallet has no USDC to bring. Send some to it on Arbitrum Sepolia, Base Sepolia or BNB Chain, then check again.");
  assert.equal(emptyWords([source({ balance: "0" }), source({ token: "0xother", balance: "0" })]), "This wallet has no USDC to bring. Send some to it on Arbitrum Sepolia, then check again.");
  assert.equal(nothingToBring([source({ balance: "0" }), source({ balance: "5" })]), false); // one holds its minimum
  assert.equal(nothingToBring([source({ balance: "0" }), source({ balance: null })]), false); // an unread one might hold some
  assert.equal(nothingToBring([]), false);
  assert.equal(nothingToBring(null), false);
});

test("a transfer is asked about often at first, then less", () => {
  assert.deepEqual([pollDelay(0), pollDelay(59_999), pollDelay(60_000), pollDelay(10 * 60_000)], [4_000, 4_000, 10_000, 30_000]);
});

test("a wallet that has never seen the chain is told what it needs to add it", () => {
  assert.equal(chainHex(421614), "0x66eee");
  assert.deepEqual(chainParams(source()), {
    chainId: "0x66eee", chainName: "Arbitrum Sepolia", rpcUrls: ["https://sepolia-rollup.arbitrum.io/rpc"], blockExplorerUrls: ["https://sepolia.arbiscan.io"],
    nativeCurrency: { name: "ETH", symbol: "ETH", decimals: 18 },
  });
});

// The quick route (LI.FI) on a source that has one, and a chain's own coin as a source.

const quick = (over = {}) => source({ chain_id: 8453, chain: "Base", fast: { min_usd: "10" }, ...over });
const eth = (over = {}) => source({
  chain_id: 8453, chain: "Base", symbol: "ETH", token: "0x0000000000000000000000000000000000000000", decimals: 18, provider: "lifi", coin: true,
  usd_price: "1500", gas_reserve: "0.0003", balance: "0.05", min_usd: "10", ...over,
});

test("the quick route has its own minimum, and is said to cost something", () => {
  assert.equal(amountProblem(quick(), "7"), null); // the free route takes it
  assert.equal(amountProblem(quick(), "7", true), "AMOUNT_BELOW_MIN");
  assert.equal(amountProblem(quick(), "10", true), null);
  assert.equal(amountProblem(source(), "7", true), null); // a source with no quick route has only its own rules
  assert.equal(suggestAmount(quick({ balance: "400" }), 0, true), "10");
  assert.equal(suggestAmount(quick({ balance: "400" }), 0), "5");
  assert.equal(suggestAmount(quick({ balance: "8" }), 50, true), ""); // too little for the quick route's minimum
  assert.equal(limitWords(quick()), "From 5 to 250 USDC in one transfer.");
  assert.equal(limitWords(source({ max_usd: "10000" })), "From 5 to 10,000 USDC in one transfer.");
  assert.equal(errorWords("AMOUNT_OVER", "max_usd=10000", source()), "The most in one transfer is 10,000 USDC.");
  assert.equal(limitWords(quick(), true), "From 10 to 250 USDC in one transfer. The quick way keeps a small share, shown before you send.");
  assert.equal(limitWords(source({ chain: "BNB Chain", symbol: "USDT", provider: "debridge", min_usd: "50" })), "From 50 to 250 USDT in one transfer. This route adds a flat fee, shown before you send.");
  assert.equal(limitWords(source({ symbol: "USDT", provider: "lifi", min_usd: "10" })), "From 10 to 250 USDT in one transfer. It is swapped to USDC on the way; the cost is shown before you send.");
});

test("a coin is limited by what it is worth, and some is left for the network fee", () => {
  assert.equal(worthOf(eth(), "0.02"), 30);
  assert.equal(worthOf(source(), "20"), 20);
  assert.equal(amountProblem(eth(), "0.02"), null);
  assert.equal(amountProblem(eth(), "0.006"), "AMOUNT_BELOW_MIN"); // 9 dollars
  assert.equal(amountProblem(eth({ balance: "1" }), "0.2"), "AMOUNT_OVER"); // 300 dollars
  assert.equal(amountProblem(eth(), "0.06"), "AMOUNT_OVER_BALANCE");
  assert.equal(amountProblem(eth(), "0.0498"), "AMOUNT_LEAVES_NO_GAS");
  assert.equal(amountProblem(eth(), "0.0497"), null);
  assert.equal(amountProblem(eth({ balance: null }), "0.1"), null);
  assert.equal(amountProblem(eth(), "0.0000000000000000001"), "AMOUNT_INVALID"); // 19 decimals
  assert.equal(errorWords("AMOUNT_BELOW_MIN", null, eth()), "The least you can bring from Base is 10 dollars' worth of ETH.");
  assert.equal(errorWords("AMOUNT_OVER", "max_usd=250", eth()), "The most in one transfer is 250 dollars' worth of ETH.");
  assert.equal(errorWords("AMOUNT_LEAVES_NO_GAS", null, eth()), "Leave at least 0.0003 ETH in the wallet for the network fee.");
  assert.equal(limitWords(eth()), "From 10 to 250 dollars' worth of ETH in one transfer. It is swapped to USDC on the way; the cost is shown before you send.");
});

test("a coin's suggested amount is dollars turned into the coin, with room for its price to move", () => {
  assert.equal(suggestAmount(eth(), 50), "0.03434"); // 50.5 dollars and 2% over, at 1500
  assert.equal(suggestAmount(eth(), 0), "0.0068"); // its minimum, and 2% over
  assert.equal(suggestAmount(eth({ balance: "0.0203" }), 50), "0.019607"); // all it can spare: 0.02 less the room, never the fee's share
  assert.equal(suggestAmount(eth({ balance: "1" }), 900), "0.163398"); // the most one transfer may be, less the room
  assert.equal(suggestAmount(eth({ balance: "0.005" }), 50), ""); // worth less than the minimum
  assert.equal(suggestAmount(eth({ balance: null }), 50), "0.03434");
  for (const lacking of [0, 3.3, 12.345, 50, 240, 900]) {
    const amount = suggestAmount(eth({ balance: "1" }), lacking);
    assert.equal(amountProblem(eth({ balance: "1" }), amount), null, `${lacking}: ${amount}`);
  }
});

test("dollars are offered before a coin, and a coin only when no dollar token holds enough", () => {
  const usdc = quick({ balance: "30" });
  const rich = eth({ balance: "2" }); // 3,000 dollars of ETH
  assert.equal(pickSource([rich, usdc]), usdc);
  assert.equal(pickSource([rich, quick({ balance: "4" })]), rich); // 4 USDC is under the minimum
  assert.equal(pickSource([quick({ balance: "0" }), eth({ balance: "0.0001" })]).symbol, "USDC"); // nothing to spare anywhere: the first listed
  // A coin with only a network fee's worth is never what a wallet is pointed at, whatever the order and however little the dollars.
  assert.equal(pickSource([eth({ balance: "0.0005" }), quick({ balance: "0" })]).symbol, "USDC");
  assert.equal(pickSource([eth({ balance: "0.0005" }), quick({ balance: "3" }), quick({ chain_id: 1, balance: "0" })]).balance, "3");
  assert.equal(pickSource([eth({ balance: "0.0005" })]).symbol, "ETH"); // unless it is all there is
  assert.deepEqual([canBring(quick({ balance: "7" })), canBring(quick({ balance: "7" }), true), canBring(eth({ balance: "0.0005" })), canBring(eth()), canBring(quick({ balance: null }))], [true, false, false, true, false]);
  assert.equal(nothingToBring([eth({ balance: "0.005" }), quick({ balance: "4" })]), true); // 7 dollars of ETH less the fee's share, and 4 USDC
  assert.equal(nothingToBring([eth({ balance: "0.02" }), quick({ balance: "4" })]), false);
  assert.equal(emptyWords([quick({ balance: "0" }), source({ chain: "Arbitrum", symbol: "USDT", balance: "0" }), eth({ balance: "0" })]),
    "This wallet has no USDC, USDT or ETH to bring. Send some to it on Base or Arbitrum, then check again.");
  assert.equal(holdingWords(eth()), "0.05 available");
});

test("a swap on the way is told as an estimate with its floor, and its cost in dollars", () => {
  const swapped = quote({ provider: "lifi", chain: "Base", symbol: "ETH", coin: true, amount_in: "0.02", worth: "30.5422", expected_out: "30.407681", min_out: "30.255568", eta_s: 10, steps: [{ kind: "send" }] });
  assert.equal(receiveWords(swapped), "About 30.4 USDC on Injective, at least 30.25");
  assert.equal(costWords(swapped), "About 0.13 dollars kept by the route and the swap");
  assert.equal(costWords({ ...swapped, expected_out: "30.56" }), "Almost nothing kept by the route and the swap"); // the swap beat the price feed
  assert.equal(signWords(swapped), "Your wallet will ask once on Base.");
  assert.equal(etaWords(swapped.eta_s), "About 10 seconds");
  const moved = quote({ provider: "lifi", fast: true, worth: "20", expected_out: "19.945411", min_out: "19.945385", eta_s: 10 });
  assert.equal(receiveWords(moved), "About 19.94 USDC on Injective"); // nothing swapped: the figure, rounded down to the cent
  assert.equal(costWords(moved), "About 0.05 USDC kept by the route");
  assert.equal(receiveWords(quote()), "About 19.99 USDC on Injective"); // never rounded up to more than arrives
  assert.equal(transferWords(transfer({ symbol: "ETH", chain: "Base", amount_in: "0.02", state: "arriving" })), "0.02 ETH from Base is on its way. You can close this page.");
});

test("what would arrive short of the smallest deposit is said before sending, with what to bring instead", () => {
  // The wallet lacks 20 on Injective; 20 sent lands 19.999668.
  assert.equal(shortWords(quote(), 20), "About 19.999668 USDC arrives, 0.000332 short of the smallest deposit. Bring 20.05 USDC instead.");
  assert.equal(shortWords(quote({ amount_in: "20.2", expected_out: "20.199668", min_out: "20.199668" }), 20), ""); // enough
  assert.equal(shortWords(quote(), 0), ""); // nothing lacking: any amount tops up
  assert.equal(shortWords(quote(), null), ""); // the wallet's balance on Injective not read: nothing said
  const swapped = quote({ coin: true, symbol: "ETH", amount_in: "0.01", expected_out: "15.2", min_out: "15.1" });
  assert.equal(shortWords(swapped, 20), "About 15.2 USDC arrives, 4.9 short of the smallest deposit. Bring a little more.");
});

test("a send the server was not told of says not to send it again", () => {
  assert.equal(
    unreportedWords("Arbitrum"),
    "Your transfer was sent on Arbitrum, but this page could not tell the server to follow it yet. Do not send it again: tell the server once more instead.",
  );
  assert.match(unreportedWords("Arbitrum", true), /can no longer follow it here\. The funds went where that transaction sent them/);
});
