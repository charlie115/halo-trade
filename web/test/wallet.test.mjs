import assert from "node:assert/strict";
import { test } from "node:test";

import { WalletError, connectWallet, providerDetail, toWalletError } from "../src/wallet.js";

function withProvider(request, run) {
  globalThis.window = { ethereum: { request } };
  return run().finally(() => {
    delete globalThis.window;
  });
}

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
