import assert from "node:assert/strict";
import { test } from "node:test";

import { WalletError, connectWallet, ensureEvmChain, getProvider, providerDetail, providerFor, toWalletError } from "../src/wallet.js";

// Bitget Wallet's provider, as its extension or its app's browser injects it.
function withProvider(request, run) {
  globalThis.window = { ethereum: { request, isBitKeep: true } };
  return run().finally(() => {
    delete globalThis.window;
  });
}

test("only Bitget Wallet is ever used: MetaMask, injected or beside it, never", () => {
  const bitget = { isBitKeep: true, isMetaMask: true };
  const metamask = { isMetaMask: true };
  globalThis.window = { ethereum: metamask };
  try {
    assert.equal(providerFor("bitget"), undefined);
    assert.equal(providerFor("metamask"), undefined);
    assert.throws(() => getProvider(), (error) => error instanceof WalletError && error.code === "NO_WALLET"); // window.ethereum is not taken instead
    globalThis.window = { ethereum: { ...metamask, providers: [metamask, bitget] } };
    assert.equal(providerFor("bitget"), bitget); // found among several
    globalThis.window = { ethereum: metamask, bitkeep: { ethereum: bitget } };
    assert.equal(providerFor("bitget"), bitget);
    assert.equal(providerFor("metamask"), undefined);
  } finally {
    delete globalThis.window;
  }
});

test("Bitget Wallet is found by each name it has gone by", () => {
  const bitget = { isBitGet: true, isMetaMask: true };
  globalThis.window = { ethereum: bitget };
  try {
    assert.equal(providerFor("bitget"), bitget);
  } finally {
    delete globalThis.window;
  }
});

// A wallet on `chain` that answers a switch with `onSwitch` the first time; records every request.
function chainWallet(chain, onSwitch) {
  const calls = [];
  let switches = 0;
  const request = async ({ method, params }) => {
    calls.push({ method, params });
    if (method === "eth_chainId") return chain;
    if (method === "wallet_switchEthereumChain") {
      switches += 1;
      if (switches === 1 && onSwitch) throw onSwitch;
      chain = params[0].chainId;
      return null;
    }
    if (method === "wallet_addEthereumChain") return null; // added, but left where it was
    throw new Error(`unexpected ${method}`);
  };
  return { calls, request };
}

test("a wallet already on the signing chain is asked nothing more", async () => {
  const wallet = chainWallet("0xaa36a7");
  await withProvider(wallet.request, () => ensureEvmChain(11155111));
  assert.deepEqual(wallet.calls.map((call) => call.method), ["eth_chainId"]);
});

test("a wallet that does not know Sepolia is offered it, then moved to it", async () => {
  for (const unknown of [
    Object.assign(new Error("Unrecognized chain ID"), { code: 4902 }),
    Object.assign(new Error("Unrecognized chain ID \"0xaa36a7\""), { code: -32603 }), // not every wallet says 4902
  ]) {
    const wallet = chainWallet("0x38", unknown);
    await withProvider(wallet.request, () => ensureEvmChain(11155111));
    assert.deepEqual(wallet.calls.map((call) => call.method),
      ["eth_chainId", "wallet_switchEthereumChain", "wallet_addEthereumChain", "eth_chainId", "wallet_switchEthereumChain"]);
    const added = wallet.calls[2].params[0];
    assert.equal(added.chainId, "0xaa36a7");
    assert.equal(added.chainName, "Sepolia");
    assert.match(added.rpcUrls[0], /^https:\/\//);
  }
});

test("a no to the switch is not met with an offer to add the chain", async () => {
  const wallet = chainWallet("0x38", Object.assign(new Error("User rejected the request."), { code: 4001 }));
  const error = await withProvider(wallet.request, () => ensureEvmChain(1)).catch((caught) => caught);
  assert.ok(error instanceof WalletError);
  assert.equal(error.code, "SWITCH_REJECTED");
  assert.deepEqual(wallet.calls.map((call) => call.method), ["eth_chainId", "wallet_switchEthereumChain"]);
});

test("a chain the page does not sign for is never offered", async () => {
  const wallet = chainWallet("0x38", Object.assign(new Error("Unrecognized chain ID"), { code: 4902 }));
  const error = await withProvider(wallet.request, () => ensureEvmChain(1439)).catch((caught) => caught);
  assert.equal(error.code, "WALLET_ERROR");
  assert.ok(!wallet.calls.some((call) => call.method === "wallet_addEthereumChain"));
});

test("a request MetaMask already has open becomes its own error, with MetaMask's words kept", async () => {
  await withProvider(async () => {
    throw Object.assign(new Error("Request of type 'wallet_requestPermissions' already pending for origin https://trade.dev.haloarena.ai. Please wait."), { code: -32002 });
  }, async () => {
    const error = await connectWallet().catch((caught) => caught);
    assert.ok(error instanceof WalletError);
    assert.equal(error.code, "REQUEST_PENDING");
    assert.equal(error.detail.code, "-32002");
    assert.match(error.detail.message, /already pending/);
  });
});

test("a no from the user stays a plain rejection with no details", () => {
  const error = toWalletError({ code: 4001, message: "User rejected the request." }, "CONNECT_REJECTED");
  assert.equal(error.code, "CONNECT_REJECTED");
  assert.equal(error.detail, null);
});

test("any other wallet error keeps its code and a short, one-line message", () => {
  const error = toWalletError({ code: -32603, message: `Internal\n  error ${"x".repeat(500)}` }, "SIGN_REJECTED");
  assert.equal(error.code, "WALLET_ERROR");
  assert.equal(error.detail.code, "-32603");
  assert.ok(error.detail.message.startsWith("Internal error x"));
  assert.ok(error.detail.message.length <= 200);
  assert.equal(providerDetail(null), null);
  assert.equal(providerDetail({}), null);
});

test("a wallet app through AppKit is offered only where the server names a project", async () => {
  const { REOWN, reownOptions, selectWallet, walletAppConnected } = await import("../src/wallet.js");
  assert.equal(reownOptions(null), null);
  assert.equal(reownOptions({ network: "testnet", reown_project_id: null }), null);
  assert.deepEqual(reownOptions({ network: "testnet", reown_project_id: "0123" }), { projectId: "0123", testnet: true });
  assert.deepEqual(reownOptions({ network: "mainnet", reown_project_id: "0123" }), { projectId: "0123", testnet: false });
  // Once one is connected it is the provider for its name, and the browser remembers that one is.
  const kept = new Map();
  globalThis.localStorage = { getItem: (key) => kept.get(key) ?? null, setItem: (key, value) => kept.set(key, value), removeItem: (key) => kept.delete(key) };
  globalThis.sessionStorage = globalThis.localStorage;
  globalThis.window = {};
  try {
    assert.equal(walletAppConnected(), false);
    const provider = { request: async () => ["0xabc"] };
    selectWallet(REOWN, provider);
    // The same wallet, watched so the page can say where to look while the app is asked (wallet-wait.js).
    const chosen = providerFor(REOWN);
    assert.equal(chosen.haloWatched, true);
    assert.deepEqual(await chosen.request({ method: "eth_accounts" }), ["0xabc"]);
    assert.equal(walletAppConnected(), true);
  } finally {
    delete globalThis.window;
    delete globalThis.localStorage;
    delete globalThis.sessionStorage;
  }
});

test("a computer connects by the app's QR code only: the extension is passed over where the server says so", async () => {
  const { qrOnly, useWalletPolicy } = await import("../src/wallet.js");
  const project = { network: "testnet", reown_project_id: "0123" };
  // A computer, a Reown project, the extension off (the server's default): the QR code only.
  assert.equal(qrOnly({ ...project, wallet_extension: false }, false), true);
  // A touch screen is the app's own browser: its injected provider stays.
  assert.equal(qrOnly({ ...project, wallet_extension: false }, true), false);
  // The extension switched back on, or no Reown project (then the extension is the only way in).
  assert.equal(qrOnly({ ...project, wallet_extension: true }, false), false);
  assert.equal(qrOnly({ network: "testnet", reown_project_id: null, wallet_extension: false }, false), false);
  assert.equal(qrOnly(null, false), false);

  const bitget = { isBitKeep: true };
  const at = (coarse) => ({ bitkeep: { ethereum: bitget }, matchMedia: (query) => ({ matches: coarse && query === "(pointer: coarse)" }) });
  try {
    globalThis.window = at(false);
    useWalletPolicy({ ...project, wallet_extension: false });
    assert.equal(providerFor("bitget"), undefined); // the extension on a computer
    globalThis.window = at(true);
    useWalletPolicy({ ...project, wallet_extension: false });
    assert.equal(providerFor("bitget"), bitget); // the app's own browser
    globalThis.window = at(false);
    useWalletPolicy({ ...project, wallet_extension: true });
    assert.equal(providerFor("bitget"), bitget);
  } finally {
    useWalletPolicy(null);
    delete globalThis.window;
  }
});

test("a wallet app through AppKit tells the page while it is asked, and only then", async () => {
  const { REOWN, onWalletWait, personalSign, selectWallet } = await import("../src/wallet.js");
  const seen = [];
  const stop = onWalletWait((now) => seen.push(now));
  let answer;
  const app = {
    request: ({ method }) => (method === "personal_sign" ? new Promise((resolve) => { answer = resolve; }) : Promise.resolve("0xaa36a7")),
    on() {},
  };
  globalThis.window = { matchMedia: () => ({ matches: false }) };
  try {
    selectWallet(REOWN, app, "Bitget Wallet");
    const { getProvider } = await import("../src/wallet.js");
    const provider = getProvider();
    assert.equal(await provider.request({ method: "eth_chainId" }), "0xaa36a7");
    assert.deepEqual(seen, []); // a read asks the owner nothing
    const signing = personalSign("0x0000000000000000000000000000000000000001", "hello");
    await Promise.resolve();
    assert.deepEqual(seen, [true]);
    answer("0xsig");
    assert.equal(await signing, "0xsig");
    assert.deepEqual(seen, [true, false]);
    assert.equal(typeof provider.on, "function"); // everything else passes through
  } finally {
    stop();
    delete globalThis.window;
  }
});

test("the wait line shows only after a moment, and says what to do when nothing came", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const { mountWalletWait } = await import("../src/wallet-wait.js");
  const { REOWN, personalSign, selectWallet } = await import("../src/wallet.js");
  const made = [];
  const element = () => {
    const el = { hidden: false, textContent: "", className: "", children: [], attributes: {}, append(...kids) { this.children.push(...kids); }, setAttribute(k, v) { this.attributes[k] = v; } };
    made.push(el);
    return el;
  };
  const doc = { body: element(), createElement: element };
  globalThis.window = { matchMedia: () => ({ matches: false }) };
  let answer;
  selectWallet(REOWN, { request: () => new Promise((resolve) => { answer = resolve; }) }, "Bitget Wallet");
  try {
    mountWalletWait(doc);
    const [bar] = doc.body.children;
    const [line, late] = bar.children;
    assert.equal(bar.attributes.role, "status");
    const signing = personalSign("0x0000000000000000000000000000000000000001", "hello");
    await Promise.resolve();
    assert.equal(bar.hidden, true); // not for a request answered at once
    t.mock.timers.tick(600);
    assert.equal(bar.hidden, false);
    assert.equal(line.textContent, "Approve it in the Bitget Wallet app on your phone.");
    assert.equal(late.hidden, true);
    t.mock.timers.tick(30_000);
    assert.equal(late.hidden, false);
    assert.match(late.textContent, /Open the Bitget Wallet app/);
    answer("0xsig");
    await signing;
    assert.equal(bar.hidden, true);
  } finally {
    delete globalThis.window;
  }
});
