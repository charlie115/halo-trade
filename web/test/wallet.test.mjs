import assert from "node:assert/strict";
import { test } from "node:test";

import { WalletError, connectWallet, providerDetail, providerFor, toWalletError } from "../src/wallet.js";

// A wallet's provider, as its extension or its app's browser injects it.
function withProvider(request, run) {
  globalThis.window = { ethereum: { request, isBitKeep: true } };
  return run().finally(() => {
    delete globalThis.window;
  });
}

test("MetaMask, Trust Wallet and Bitget Wallet are each found, and no other wallet is taken for MetaMask", () => {
  const bitget = { isBitKeep: true, isMetaMask: true };
  const trust = { isTrust: true, isMetaMask: true };
  const okx = { isOkxWallet: true, isMetaMask: true };
  const metamask = { isMetaMask: true };
  try {
    globalThis.window = { ethereum: metamask };
    assert.equal(providerFor("metamask"), metamask);
    assert.equal(providerFor("bitget"), undefined);
    assert.equal(providerFor("trust"), undefined);
    // Each found among several, and none of the others answers for MetaMask.
    globalThis.window = { ethereum: { ...okx, providers: [okx, bitget, trust, metamask] } };
    assert.equal(providerFor("metamask"), metamask);
    assert.equal(providerFor("bitget"), bitget);
    assert.equal(providerFor("trust"), trust);
    globalThis.window = { ethereum: bitget, bitkeep: { ethereum: bitget } };
    assert.equal(providerFor("metamask"), undefined);
    globalThis.window = { ethereum: okx };
    assert.equal(providerFor("metamask"), undefined);
    globalThis.window = { ethereum: trust, trustwallet: trust };
    assert.equal(providerFor("trust"), trust);
    assert.equal(providerFor("metamask"), undefined);
  } finally {
    delete globalThis.window;
  }
});

test("a phone's link opens the page in each wallet's own browser", async () => {
  const { walletLink } = await import("../src/wallet.js");
  globalThis.location = { origin: "https://trade.example", host: "trade.example" };
  try {
    assert.equal(walletLink("metamask", "/?strategy=7"), "https://link.metamask.io/dapp/trade.example/?strategy=7");
    assert.equal(walletLink("trust", "/"), "https://link.trustwallet.com/open_url?coin_id=60&url=https%3A%2F%2Ftrade.example%2F");
    assert.equal(walletLink("bitget", "/"), "https://bkcode.vip/?action=dapp&url=https%3A%2F%2Ftrade.example%2F");
    // A strategy's test link says which wallet's browser it is for.
    assert.equal(walletLink("trust", "/strategies/continue/new/abc/test"), "https://link.trustwallet.com/open_url?coin_id=60&url=https%3A%2F%2Ftrade.example%2Fstrategies%2Fcontinue%2Fnew%2Fabc%2Ftest%2Ftrust");
  } finally {
    delete globalThis.location;
  }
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
    assert.equal(providerFor(REOWN), provider);
    assert.equal(walletAppConnected(), true);
  } finally {
    delete globalThis.window;
    delete globalThis.localStorage;
    delete globalThis.sessionStorage;
  }
});
