// "Bring USDC from another chain", inside the deposit step. The wallet signs on the chain the funds
// are on; the USDC arrives at the same address on Injective. Every quote comes from our server,
// which has checked the transaction it hands over (bridge.py): this page asks no route provider
// itself, and never asks the wallet for an approval above the amount.
import { ApiError, api } from "./api.js";
import { WalletError, getProvider, toWalletError } from "./wallet.js";
import {
  amountForUsd, amountProblem, canBring, chainHex, chainParams, costWords, emptyWords, errorWords, etaWords, holdingWords, limitWords, nothingToBring, pickSource, pollDelay, progressOf,
  receiveWords, settled, shortWords, signWords, sourceKey, suggestAmount, transferWords, trim, unreportedWords,
} from "./bring-model.js";

const PENDING_KEY = "halo-bring-pending";
const MINED_POLL_MS = 2_000;
const MINED_TIMEOUT_MS = 5 * 60_000;
const UNKNOWN_CHAIN = 4902; // EIP-3085: the wallet has never been told of this chain
const TYPING_MS = 700; // the cost is asked for once the amount has stopped changing this long
// What the server says about a reported transfer that will never change: the page stops offering to report it.
const REFUSED_FOR_GOOD = new Set(["QUOTE_EXPIRED", "TX_USED", "ALREADY_SENT", "INFLOW_NOT_FOUND"]);

function node(tag, className, text) {
  const made = document.createElement(tag);
  if (className) made.className = className;
  if (text !== undefined) made.textContent = text;
  return made;
}

const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

// A send the wallet signed, until the server has it: {eth, id, hash, chain, url}. Kept across a reload
// and a new sign-in, so the transfer is reported then, and never offered to be sent again meanwhile.
function readPending(eth) {
  try {
    const saved = JSON.parse(localStorage.getItem(PENDING_KEY) || "null");
    return saved && saved.eth === eth && saved.id && saved.hash ? saved : null;
  } catch {
    return null;
  }
}

function writePending(value) {
  try {
    if (value) localStorage.setItem(PENDING_KEY, JSON.stringify(value));
    else localStorage.removeItem(PENDING_KEY);
  } catch {
    // Without storage a reload in the next second loses the transaction's hash; the transfer itself is unaffected.
  }
}

async function onChain(source) {
  const provider = getProvider();
  const current = await provider.request({ method: "eth_chainId" });
  if (current && parseInt(current, 16) === source.chain_id) return;
  try {
    await provider.request({ method: "wallet_switchEthereumChain", params: [{ chainId: chainHex(source.chain_id) }] });
  } catch (error) {
    if (!error || (error.code !== UNKNOWN_CHAIN && error.data?.originalError?.code !== UNKNOWN_CHAIN)) throw toWalletError(error, "SWITCH_REJECTED");
    try {
      await provider.request({ method: "wallet_addEthereumChain", params: [chainParams(source)] });
    } catch (inner) {
      throw toWalletError(inner, "SWITCH_REJECTED");
    }
  }
}

async function sendStep(eth, step) {
  try {
    return await getProvider().request({ method: "eth_sendTransaction", params: [{ from: eth, to: step.to, data: step.data, value: step.value }] });
  } catch (error) {
    throw toWalletError(error, "SEND_REJECTED");
  }
}

// The approval has to be in a block before the wallet will estimate the send that spends it.
async function mined(hash) {
  const provider = getProvider();
  const until = Date.now() + MINED_TIMEOUT_MS;
  while (Date.now() < until) {
    let receipt = null;
    try {
      receipt = await provider.request({ method: "eth_getTransactionReceipt", params: [hash] });
    } catch {
      // The wallet's node may miss one read; the next one asks again.
    }
    if (receipt) {
      if (receipt.status !== "0x1") throw new WalletError("APPROVAL_FAILED");
      return;
    }
    await wait(MINED_POLL_MS);
  }
  throw new WalletError("NOT_MINED");
}

/** `who()` gives {eth, session} or null. `lacking()` is how much USDC the wallet still needs on
 * Injective for the smallest deposit, or null while its balance there is not known; `room()` is how
 * much more the trading account may take, for an amount when nothing is lacking. `onArrived(transfer)`
 * runs once when one lands. `onLacking(yes)` hears whether the wallet has too little to deposit and
 * this block is there to help, so the page can put the deposit form aside meanwhile. `onSessionEnd()`
 * is told when the server says the sign-in ran out: the page asks for it again, and a transfer on its
 * way is picked up from the server's list (or from this browser, if it was not reported yet) after.
 *
 * The cost is asked for by itself, once a source and an amount are there and the block is open, and
 * again when either changes: the reader's one step is Send. The agent's chat drives the same transfer
 * from a card (`createBringCard`), through `prepare` and `send`. */
export function createBring(root, { who, lacking, room = () => 0, onArrived, onLacking = () => {}, onSessionEnd = () => {} }) {
  // `unreported`: a send the wallet signed that the server has not taken yet (phase "reporting" while
  // it is being told, "unreported" when that failed). From the signature on, nothing here sends it again.
  const view = {
    sources: null, picked: null, quote: null, transfer: null, phase: "idle", doing: "", error: "", loadedFor: null, off: false, typed: false, opened: false,
    fast: false, followToken: 0, startedMs: 0, putAside: new Set(), askedFor: null, claim: 0, unreported: null,
    allChains: false, // chains holding nothing are folded under "Other chains" until asked for
  };
  const listeners = new Set();
  let typingTimer = null;

  const summary = node("summary", "", "Bring USDC from another chain");
  const lead = node("p", "bring-note", "It arrives at this same address on Injective, ready to deposit below.");
  const form = node("div", "bring-form");
  const sourcesBox = node("fieldset", "bring-sources");
  sourcesBox.append(node("legend", "", "From"));
  const amountLabel = node("label", "bring-field");
  amountLabel.htmlFor = "bring-amount";
  const amountName = node("span", "", "Amount");
  const amount = node("input");
  amount.id = "bring-amount";
  amount.type = "text";
  amount.inputMode = "decimal";
  amount.autocomplete = "off";
  amountLabel.append(amountName, amount);
  // A source with a second, quicker route: free and slow unless this is ticked.
  const fastLabel = node("label", "bring-fast");
  const fastBox = node("input");
  fastBox.type = "checkbox";
  fastBox.id = "bring-fast";
  fastLabel.append(fastBox, node("span", "", "Send it the quick way: seconds instead of minutes, for a small fee"));
  const others = node("button", "inline bring-others");
  others.type = "button";
  const hint = node("p", "bring-note small");
  // A wallet with nothing on any of these chains: what to do, and a way to look again once it has.
  const empty = node("p", "bring-note bring-empty");
  const recheck = node("button", "inline", "Check again");
  recheck.type = "button";
  const cost = node("dl", "bring-cost");
  const costRows = {};
  for (const [key, label] of [["receive", "You receive"], ["cost", "Cost"], ["takes", "Takes"]]) {
    costRows[key] = node("dd");
    cost.append(node("dt", "", label), costRows[key]);
  }
  const signs = node("p", "bring-note");
  // What arrives would still leave the wallet short of the smallest deposit.
  const short = node("p", "bring-note bring-short is-caution");
  const costButton = node("button", "", "See the cost");
  costButton.type = "button";
  costButton.id = "bring-cost-btn";
  const sendButton = node("button", "primary", "Send");
  sendButton.type = "button";
  sendButton.id = "bring-send-btn";
  const actions = node("div", "bring-actions");
  actions.append(costButton, sendButton, recheck);
  form.append(sourcesBox, others, empty, amountLabel, fastLabel, hint, cost, signs, short, actions);

  const following = node("div", "bring-following");
  const status = node("p", "bring-status");
  status.setAttribute("role", "status");
  const steps = node("ol", "bring-steps");
  const links = node("p", "bring-note small bring-links");
  const againButton = node("button", "inline", "Bring more");
  againButton.type = "button";
  const retryButton = node("button", "primary", "Tell the server again");
  retryButton.type = "button";
  following.append(status, steps, links, retryButton, againButton);

  const failure = node("p", "bring-error");
  failure.setAttribute("role", "alert");
  const doing = node("p", "bring-note bring-doing");
  doing.setAttribute("role", "status");
  const body = node("div", "bring-body");
  body.append(lead, form, doing, following, failure);
  root.replaceChildren(summary, body);

  const busy = () => ["loading", "quoting", "signing", "reporting"].includes(view.phase);
  const held = () => ["signing", "reporting", "unreported"].includes(view.phase); // a transfer signed, or being signed: no other is started
  // What a quote was last asked for: the source, the amount and the way. A quote for anything else is asked again.
  const wantedKey = () => {
    const source = pickedSource();
    return source ? `${sourceKey(source)}|${amount.value.trim()}|${view.fast && Boolean(source.fast)}` : null;
  };
  const pickedSource = () => (view.sources || []).find((source) => sourceKey(source) === view.picked) || null;

  function fail(error, source = pickedSource()) {
    const code = error instanceof ApiError || error instanceof WalletError ? error.code : "NETWORK";
    view.error = errorWords(code === "ROUTE_BUSY" && view.fast ? "ROUTE_BUSY_FAST" : code, error instanceof ApiError ? error.limit : null, source);
  }

  // The server's sign-in ran out: the page asks for it again. True when that was the error.
  function ended(error) {
    if (!(error instanceof ApiError && error.code === "SESSION_REQUIRED")) return false;
    onSessionEnd();
    return true;
  }

  function renderSources() {
    const existing = new Map([...sourcesBox.querySelectorAll("label")].map((label) => [label.dataset.key, label]));
    // The chains that hold something come first; the rest wait under "Other chains". When none holds
    // anything, every one shows (the note above them says what to do).
    const emptyHere = (source) => source.balance !== null && Number(source.balance) === 0;
    const sources = view.sources || [];
    const folded = view.allChains || !sources.some((source) => !emptyHere(source)) ? 0 : sources.filter((source) => emptyHere(source) && sourceKey(source) !== view.picked).length;
    others.hidden = folded === 0;
    others.textContent = `Other chains (${folded})`;
    for (const source of view.sources || []) {
      const key = sourceKey(source);
      let label = existing.get(key);
      if (!label) {
        label = node("label", "bring-source");
        label.dataset.key = key;
        const radio = node("input");
        radio.type = "radio";
        radio.name = "bring-source";
        radio.value = key;
        radio.addEventListener("change", () => {
          if (view.phase === "quoted") view.phase = "idle";
          view.picked = key;
          view.quote = null;
          view.error = "";
          view.fast = false;
          if (!view.typed) amount.value = suggestAmount(source, wantedUsd());
          render();
          askSoon(0);
        });
        label.append(radio, node("span", "bring-source-name"), node("span", "bring-source-held"));
        sourcesBox.append(label);
      }
      existing.delete(key);
      const [radio, name, holding] = label.children;
      radio.checked = key === view.picked;
      radio.disabled = busy();
      name.textContent = `${source.chain} · ${source.symbol}`;
      holding.textContent = holdingWords(source);
      label.classList.toggle("is-empty", emptyHere(source));
      label.hidden = folded > 0 && emptyHere(source) && key !== view.picked;
    }
    for (const stale of existing.values()) stale.remove();
  }

  function renderTransfer() {
    const transfer = view.transfer;
    status.textContent = transferWords(transfer);
    steps.replaceChildren(...progressOf(transfer).map((step) => {
      const item = node("li", `is-${step.state}`, step.label);
      if (step.state === "now") item.setAttribute("aria-current", "step");
      return item;
    }));
    const made = [];
    for (const [url, text] of [[transfer.source_url, `On ${transfer.chain}`], [transfer.dest_url, "On Injective"]]) {
      if (!url) continue;
      const link = node("a", "", `${text} ↗`);
      link.href = url;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      made.push(link);
    }
    links.replaceChildren(...made.flatMap((link, index) => (index ? [" · ", link] : [link])));
    links.hidden = made.length === 0;
    againButton.hidden = !settled(transfer) && transfer.state !== "check"; // one being looked into does not hold up the next
  }

  function renderUnreported() {
    const sent = view.unreported;
    status.textContent = view.phase === "reporting" ? `Sent on ${sent.chain}. Telling the server to follow it.` : unreportedWords(sent.chain, sent.final);
    steps.replaceChildren();
    links.replaceChildren();
    if (sent.url) {
      const link = node("a", "", `On ${sent.chain} ↗`);
      link.href = sent.url;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      links.append(link);
    }
    links.hidden = !sent.url;
    retryButton.hidden = view.phase !== "unreported" || Boolean(sent.final);
    againButton.hidden = !sent.final;
  }

  function render() {
    root.hidden = view.off || !who() || view.sources === null;
    const lack = lacking();
    onLacking(!root.hidden && lack !== null && lack > 0);
    if (root.hidden) return;
    const source = pickedSource();
    const nothing = view.phase === "idle" && nothingToBring(view.sources);
    empty.textContent = nothing ? emptyWords(view.sources) : "";
    empty.hidden = !nothing;
    amountLabel.hidden = nothing;
    fastLabel.hidden = nothing || !source || !source.fast;
    recheck.hidden = !nothing;
    recheck.disabled = busy();
    const showUnreported = Boolean(view.unreported) && (view.phase === "reporting" || view.phase === "unreported");
    const showFollowing = (view.phase === "following" && view.transfer) || showUnreported;
    form.hidden = Boolean(showFollowing);
    following.hidden = !showFollowing;
    if (showUnreported) renderUnreported();
    else if (showFollowing) {
      retryButton.hidden = true;
      renderTransfer();
    }
    renderSources();
    const quoted = view.phase === "quoted" || view.phase === "signing";
    amount.disabled = view.phase === "signing" || view.phase === "loading";
    fastBox.checked = view.fast;
    fastBox.disabled = busy();
    amountName.textContent = source ? `Amount in ${source.symbol}` : "Amount";
    cost.hidden = !view.quote;
    signs.hidden = !view.quote;
    if (view.quote) {
      const quote = view.quote;
      costRows.receive.textContent = receiveWords(quote);
      costRows.cost.textContent = costWords(quote);
      costRows.takes.textContent = etaWords(quote.eta_s);
      signs.textContent = signWords(quote);
    }
    short.textContent = view.quote ? shortWords(view.quote, lacking()) : "";
    short.hidden = !short.textContent;
    const noGas = source && source.has_gas === false;
    hint.textContent = source
      ? noGas
        ? errorWords("NO_GAS", null, source)
        : limitWords(source, view.fast)
      : "";
    hint.classList.toggle("is-caution", Boolean(noGas));
    hint.hidden = nothing;
    // The cost comes by itself; the button is there only to ask again after a failed answer.
    costButton.hidden = quoted || nothing || view.phase === "quoting" || !view.error;
    costButton.disabled = busy() || !source || Boolean(noGas);
    costButton.textContent = "Try again";
    sendButton.hidden = !quoted;
    sendButton.disabled = busy();
    sendButton.textContent = view.phase === "signing" ? "Waiting for your wallet" : "Send";
    doing.textContent = view.phase === "quoting" ? "Getting the cost" : showUnreported ? "" : view.doing;
    doing.hidden = !doing.textContent;
    failure.textContent = view.error;
    failure.hidden = !view.error;
    listeners.forEach((listener) => listener());
  }

  // What the reader wants brought when nothing is lacking: what the account still has room for.
  function wantedUsd() {
    const lack = lacking();
    return lack !== null && lack > 0 ? lack : Math.max(0, Number(room()) || 0);
  }

  // Asks for the cost once the source and amount have settled, while the block is open. Never for the same thing twice.
  function askSoon(delay) {
    clearTimeout(typingTimer);
    typingTimer = setTimeout(() => {
      const key = wantedKey();
      if (!key || key === view.askedFor || view.phase !== "idle" || !root.open || root.hidden || !amount.value.trim()) return;
      askCost();
    }, delay);
  }

  // Opened once by itself, for a wallet that has too little on Injective. After that it is the reader's to open and close.
  function openIfLacking() {
    if (!view.opened && !view.off && view.sources !== null && (lacking() || 0) > 0) root.open = true;
  }

  async function follow(transfer) {
    const token = ++view.followToken;
    view.transfer = transfer;
    view.phase = "following";
    view.startedMs = Date.now();
    view.doing = "";
    render();
    while (token === view.followToken && !settled(view.transfer) && view.transfer.state !== "check") {
      await wait(pollDelay(Date.now() - view.startedMs));
      const signedIn = who();
      if (token !== view.followToken || !signedIn) return;
      try {
        view.transfer = (await api.bridgeStatus(signedIn.eth, signedIn.session, transfer.id)).transfer;
        view.error = "";
      } catch (error) {
        if (ended(error)) return; // signing in again picks it up from the server's list
        // One missed answer is not news: the next one asks again.
      }
      render();
    }
    if (token === view.followToken && view.transfer.state === "arrived") onArrived(view.transfer);
  }

  async function report(signedIn, sent) {
    writePending({ eth: signedIn.eth, ...sent });
    const answer = await api.bridgeSent(signedIn.eth, signedIn.session, sent.id, sent.hash);
    writePending(null);
    return answer.transfer;
  }

  /** The wallet sent it: the server is told, and the transfer followed. When the server cannot be told,
   * the page says so and offers to tell it again; it never offers to send it again. */
  async function deliver(signedIn, sent) {
    view.unreported = sent;
    view.quote = null;
    view.typed = false;
    view.phase = "reporting";
    view.error = "";
    view.doing = "";
    render();
    try {
      const transfer = await report(signedIn, sent);
      view.unreported = null;
      follow(transfer);
    } catch (error) {
      if (error instanceof ApiError && REFUSED_FOR_GOOD.has(error.code)) {
        writePending(null);
        view.unreported = { ...sent, final: true }; // never to be followed here: said once, then the reader moves on
      }
      view.phase = "unreported";
      fail(error);
      render();
      ended(error);
    }
  }

  function retry() {
    const signedIn = who();
    if (!signedIn || view.phase !== "unreported" || !view.unreported || view.unreported.final) return;
    deliver(signedIn, view.unreported);
  }

  async function load() {
    const signedIn = who();
    if (!signedIn || view.off) {
      render();
      return;
    }
    view.loadedFor = signedIn.eth;
    if (view.sources === null) view.phase = "loading";
    try {
      const answer = await api.bridgeSources(signedIn.eth, signedIn.session);
      if (who()?.eth !== signedIn.eth) return;
      view.sources = answer.sources;
      // The best source to bring from, unless the reader has chosen one that holds enough or typed an amount.
      let source = pickedSource();
      if (!source || (!view.typed && !canBring(source))) {
        source = pickSource(view.sources);
        view.picked = source ? sourceKey(source) : null;
        view.fast = false;
      }
      if (source && !view.typed && !view.quote) amount.value = suggestAmount(source, wantedUsd());
      if (view.phase === "loading") view.phase = "idle";
      const pending = readPending(signedIn.eth);
      // One on its way is followed; failing that, the newest one being looked into is shown as it stands.
      let open = answer.transfers.find((transfer) => ["sent", "arriving"].includes(transfer.state))
        || (answer.transfers[0]?.state === "check" && !view.putAside.has(answer.transfers[0].id) ? answer.transfers[0] : null);
      if (pending && answer.transfers.some((transfer) => transfer.id === pending.id)) {
        writePending(null); // the server has it already
      } else if (pending && !held()) {
        // Signed here before, and the server never heard of it: tell it now, and until it has, offer nothing else.
        const { eth: _eth, ...sent } = pending;
        root.open = true;
        await deliver(signedIn, { chain: "the source chain", url: null, ...sent });
        return;
      }
      if (open && view.phase !== "following" && !held()) {
        root.open = true;
        follow(open);
        return;
      }
    } catch (error) {
      if (error instanceof ApiError && (error.code === "BRIDGE_OFF" || error.code === "HTTP_404")) view.off = true;
      else if (view.sources === null) view.sources = [];
      if (view.phase === "loading") view.phase = "idle";
      if (!view.off) fail(error);
      if (ended(error)) return;
    }
    render();
    openIfLacking();
    askSoon(0);
  }

  async function askCost() {
    const signedIn = who();
    const source = pickedSource();
    if (!signedIn || !source || busy()) return;
    const fast = view.fast && Boolean(source.fast);
    const key = wantedKey();
    view.askedFor = key;
    const problem = amountProblem(source, amount.value, fast);
    view.error = problem ? errorWords(problem, fast && problem === "AMOUNT_BELOW_MIN" ? `min_usd=${source.fast.min_usd}` : null, source) : "";
    view.quote = null;
    if (problem) {
      render();
      return;
    }
    view.phase = "quoting";
    render();
    try {
      const quote = await api.bridgeQuote(signedIn.eth, signedIn.session, source.chain_id, source.token, amount.value.trim(), fast);
      if (wantedKey() !== key) {
        view.phase = "idle"; // changed while it was asked: this answer is for something else
        render();
        askSoon(0);
        return;
      }
      view.quote = quote;
      view.phase = "quoted";
    } catch (error) {
      view.phase = "idle";
      fail(error, source);
      if (ended(error)) return;
    }
    render();
  }

  async function send() {
    const signedIn = who();
    const source = pickedSource();
    if (!signedIn || !source || !view.quote || busy()) return;
    view.phase = "signing";
    view.error = "";
    try {
      let quote = view.quote;
      while (quote.steps.length) {
        if (Date.now() >= quote.expires_ms) {
          // The approval outlasted the quote: ask again. What was approved still stands, so only the send is left.
          view.doing = "Refreshing the quote";
          render();
          quote = view.quote = await api.bridgeQuote(signedIn.eth, signedIn.session, source.chain_id, source.token, quote.amount_in, Boolean(quote.fast));
          continue;
        }
        const [step] = quote.steps;
        view.doing = step.kind === "approve" ? `Approve ${trim(quote.amount_in)} ${quote.symbol} in your wallet` : "Confirm the transfer in your wallet";
        render();
        await onChain(source);
        const hash = await sendStep(signedIn.eth, step);
        if (step.kind === "approve") {
          view.doing = `Waiting for ${source.chain} to confirm the approval`;
          render();
          await mined(hash);
          // Approved: only the send is left, also when the reader stops here and presses Send again later.
          quote = view.quote = { ...quote, steps: quote.steps.slice(1) };
          continue;
        }
        // On its way from here: whatever happens next, this page never offers to send it again.
        await deliver(signedIn, { id: quote.id, hash, chain: source.chain, url: `${source.wallet_chain.explorer}/tx/${String(hash).toLowerCase()}` });
        return;
      }
    } catch (error) {
      view.phase = view.quote ? "quoted" : "idle";
      view.doing = "";
      fail(error, source);
      if (ended(error)) return;
      render();
    }
  }

  amount.addEventListener("input", () => {
    view.typed = true;
    view.error = "";
    if (view.phase === "quoted") view.phase = "idle";
    view.quote = null;
    render();
    askSoon(TYPING_MS);
  });
  amount.addEventListener("keydown", (event) => {
    if (event.key === "Enter") askSoon(0);
  });
  others.addEventListener("click", () => {
    view.allChains = true;
    render();
  });
  fastBox.addEventListener("change", () => {
    view.fast = fastBox.checked;
    if (view.phase === "quoted") view.phase = "idle";
    view.quote = null;
    view.error = "";
    const source = pickedSource();
    if (source && !view.typed) amount.value = suggestAmount(source, wantedUsd(), view.fast);
    render();
    askSoon(0);
  });
  costButton.addEventListener("click", askCost);
  recheck.addEventListener("click", load);
  sendButton.addEventListener("click", send);
  retryButton.addEventListener("click", retry);
  againButton.addEventListener("click", () => {
    view.followToken += 1;
    if (view.transfer) view.putAside.add(view.transfer.id); // read: starting another does not bring it back
    view.transfer = null;
    view.unreported = null;
    view.phase = "idle";
    view.error = "";
    load();
  });
  root.addEventListener("toggle", () => {
    view.opened = view.opened || root.open;
    if (root.open) askSoon(0);
  });

  /** The chat's card: this source, this many dollars (or what fits), this way. The cost is asked for
   * at once. A transfer already being signed or on its way is left as it is: the card shows that one. */
  async function prepare(wanted) {
    if (held() || (view.phase === "following" && view.transfer && !settled(view.transfer))) return;
    if (view.phase === "following") {
      view.followToken += 1;
      view.transfer = null;
      view.phase = "idle";
    }
    const signedIn = who();
    if (!signedIn) {
      view.error = errorWords("SESSION_REQUIRED");
      render();
      return;
    }
    if (view.sources === null || view.loadedFor !== signedIn.eth) await load();
    if (view.phase === "following" || held()) return; // reading the sources found one already on its way, or one not yet reported
    const source = (view.sources || []).find((found) => found.chain_id === wanted.chain_id && found.token === wanted.token);
    if (!source) {
      view.error = errorWords("SOURCE_UNKNOWN");
      render();
      return;
    }
    clearTimeout(typingTimer);
    view.picked = sourceKey(source);
    view.fast = Boolean(wanted.fast && source.fast);
    view.typed = true; // the card's amount stays, whatever the balances do
    view.quote = null;
    view.error = "";
    if (view.phase === "quoted") view.phase = "idle";
    amount.value = wanted.usd ? amountForUsd(source, wanted.usd) : suggestAmount(source, wantedUsd(), view.fast);
    if (!amount.value) {
      view.error = errorWords("AMOUNT_BELOW_MIN", null, source);
      render();
      return;
    }
    await askCost();
  }

  render();
  return {
    /** The wallet or its balances changed: read the sources once for a new wallet, and open the block when funds are lacking. */
    update() {
      const signedIn = who();
      if (!signedIn) {
        view.followToken += 1;
        Object.assign(view, { sources: null, picked: null, quote: null, transfer: null, phase: "idle", doing: "", error: "", loadedFor: null, typed: false, fast: false, unreported: null });
        amount.value = "";
        render();
        return;
      }
      if (view.loadedFor !== signedIn.eth) {
        Object.assign(view, { sources: null, picked: null, quote: null, transfer: null, phase: "idle", doing: "", error: "", typed: false, fast: false, unreported: null });
        load();
        return;
      }
      openIfLacking();
      const source = pickedSource();
      if (source && !view.typed && view.phase === "idle") amount.value = suggestAmount(source, lacking(), view.fast);
      render();
    },
    /** After the page switched every button back on: this block's own state again. */
    sync: render,
    reload: load,
    prepare,
    send,
    retry,
    askAgain: askCost,
    /** What the block shows now, for the chat's card: read only. */
    snapshot: () => ({
      phase: view.phase, quote: view.quote, transfer: view.transfer, error: view.error, doing: view.doing,
      source: pickedSource(), amount: amount.value.trim(), fast: view.fast, unreported: view.unreported,
      short: view.quote ? shortWords(view.quote, lacking()) : "",
    }),
    subscribe(listener) {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
    /** The newest card takes the transfer over; an older one says it was replaced. */
    claim: () => ++view.claim,
    claimed: () => view.claim,
  };
}

/** The chat's card for a transfer in: what the agent picked, the cost once the route has answered,
 * and the one button the wallet answers to. Then the transfer as it goes, and, once it has arrived,
 * the deposit into the trading account. `deposit(usd)` resolves when the deposit is done and throws
 * a sentence when it is not; `depositPlan(arrived)` is {usd, short, note}: how much the account may take
 * now, of what arrived and what was in the wallet already (0 when that is under its minimum: `short`),
 * and what to say about it (why nothing can go in yet, or what stays in the wallet). */
export function createBringCard(bring, wanted, { deposit, depositPlan, open }) {
  const card = node("section", "bring-card");
  card.setAttribute("aria-label", "Bring funds to Injective");
  const mine = bring.claim();
  const local = { dismissed: false, depositing: false, deposited: null, depositError: "" };
  const title = node("h3", "bring-card-title", "Bring funds to Injective");
  const facts = node("dl", "bring-card-facts");
  const note = node("p", "bring-card-note");
  const status = node("p", "bring-card-status");
  status.setAttribute("role", "status");
  const steps = node("ol", "bring-steps");
  const failure = node("p", "bring-card-error");
  failure.setAttribute("role", "alert");
  const actions = node("div", "proposal-actions");
  const primary = node("button", "primary");
  primary.type = "button";
  const secondary = node("button", "inline");
  secondary.type = "button";
  actions.append(primary, secondary);
  card.append(title, facts, note, steps, status, failure, actions);

  function row(label, value) {
    return [node("dt", "", label), node("dd", "", value)];
  }

  function paint() {
    const stale = bring.claimed() !== mine;
    const now = bring.snapshot();
    const { quote, transfer, source, unreported } = now;
    card.dataset.state = stale ? "stale" : local.dismissed ? "dismissed" : now.phase;
    const rows = [];
    if (source) rows.push(...row("From", `${source.chain} · ${source.symbol}`));
    if (quote && !transfer) {
      rows.push(...row("You send", `${trim(quote.amount_in)} ${quote.symbol}`), ...row("You receive", receiveWords(quote)), ...row("Cost", costWords(quote)), ...row("Takes", etaWords(quote.eta_s)));
    }
    facts.replaceChildren(...rows);
    facts.hidden = !rows.length || stale;
    let line = "";
    let error = "";
    let main = null;
    let other = null;
    let caution = "";
    if (stale) {
      line = "Replaced by a newer one.";
    } else if (local.dismissed) {
      line = "Put aside. Nothing was sent.";
    } else if (unreported && (now.phase === "reporting" || now.phase === "unreported")) {
      // Signed and sent: the one thing left is telling the server. Never a second signature.
      line = now.phase === "reporting" ? `Sent on ${unreported.chain}. Telling the server to follow it.` : unreportedWords(unreported.chain, unreported.final);
      main = now.phase === "reporting" ? ["Telling the server", true] : unreported.final ? null : ["Tell the server again", false, () => bring.retry()];
      error = now.error;
    } else if (transfer) {
      line = transferWords(transfer);
      const plan = transfer.state === "arrived" ? depositPlan(Number(transfer.amount_out)) : { usd: 0, note: "" };
      if (local.deposited !== null) line = `Deposited ${trim(local.deposited)} USDC into your agent's account.`;
      else {
        caution = plan.note;
        if (plan.usd > 0) main = local.depositing ? ["Waiting for your wallet", true] : [`Deposit ${trim(plan.usd)} USDC`, false, () => depositNow(plan.usd)];
        else if (plan.short) main = ["Bring more", false, () => open()];
      }
      error = local.depositError;
    } else if (now.phase === "loading" || now.phase === "quoting") {
      line = "Getting the cost";
    } else if (quote) {
      line = now.phase === "signing" ? now.doing || "Waiting for your wallet" : signWords(quote);
      main = now.phase === "signing" ? ["Waiting for your wallet", true] : ["Sign in your wallet", false, () => bring.send()];
      if (now.phase !== "signing") other = ["Not now", () => { local.dismissed = true; paint(); }];
      caution = now.short;
      error = now.error;
    } else {
      error = now.error || "The cost could not be read.";
      main = ["Try again", false, () => bring.prepare(wanted)];
      other = ["Change it", () => open()];
    }
    note.textContent = stale || local.dismissed ? "" : caution || (transfer || unreported ? "" : "Nothing moves until your wallet signs.");
    note.classList.toggle("is-caution", Boolean(caution) && !stale && !local.dismissed);
    note.hidden = !note.textContent;
    status.textContent = line;
    status.hidden = !line;
    steps.replaceChildren(...(transfer && !stale ? progressOf(transfer).map((step) => {
      const item = node("li", `is-${step.state}`, step.label);
      if (step.state === "now") item.setAttribute("aria-current", "step");
      return item;
    }) : []));
    steps.hidden = !transfer || stale;
    failure.textContent = error;
    failure.hidden = !error || stale;
    primary.hidden = !main || stale || local.dismissed;
    if (main) {
      primary.textContent = main[0];
      primary.disabled = main[1];
      primary.onclick = main[2] || null;
    }
    secondary.hidden = !other || stale;
    if (other) {
      secondary.textContent = other[0];
      secondary.onclick = other[1];
    }
  }

  async function depositNow(usd) {
    local.depositing = true;
    local.depositError = "";
    paint();
    try {
      await deposit(usd);
      local.deposited = usd;
    } catch (error) {
      local.depositError = String(error && error.message ? error.message : error);
    }
    local.depositing = false;
    paint();
  }

  bring.subscribe(paint);
  paint();
  bring.prepare(wanted);
  return card;
}
