// All requests after a choice go to the same provider, even with both extensions installed.

export class WalletError extends Error {
  constructor(code, message, detail = null) {
    super(message || code);
    this.code = code;
    // The wallet's own code and words, shown under "Details" so an unclear error can be traced.
    this.detail = detail;
  }
}

// EIP-1193: 4001 the user said no; -32002 the wallet already has this site's request open and will
// not open another (a reload does not clear it: the request waits inside MetaMask).
const USER_REJECTED = 4001;
const REQUEST_PENDING = -32002;
const DETAIL_CHARS = 200;

const providerKey = "halo-trade-wallet";
const announced = new Map();
let selected = null;
// A wallet app connected through Reown's AppKit (reown.js): its provider, once that has connected or resumed.
export const REOWN = "reown";
let reownProvider = null;
let reownAppName = null; // what the wallet app said its name is, when it connected through AppKit
// A wallet app stays connected to this browser until it is let go, here or in the app. Kept as a
// mark so the chooser can offer that without loading AppKit to ask.
const reownKey = "halo-trade-wallet-app";

export function walletAppConnected() {
  try {
    return localStorage.getItem(reownKey) === "1";
  } catch {
    return false;
  }
}

function markWalletApp(yes) {
  try {
    if (yes) localStorage.setItem(reownKey, "1");
    else localStorage.removeItem(reownKey);
  } catch {
    // Without storage the offer to let it go is simply not shown.
  }
}

/** Ends the connection to the wallet app, so another one can be connected. `reown` as for `readyWallet`. */
export async function forgetWalletApp(reown) {
  const { disconnectReown } = await import("./reown.js");
  await disconnectReown(reown);
  if (selected === reownProvider) selected = null;
  reownProvider = null;
  markWalletApp(false);
  try {
    if (sessionStorage.getItem(providerKey) === REOWN) sessionStorage.removeItem(providerKey);
  } catch {
    // Nothing was kept.
  }
}
if (typeof window !== "undefined" && window.addEventListener) {
  window.addEventListener("eip6963:announceProvider", ({ detail }) => {
    if (detail?.info?.rdns && detail.provider?.request) announced.set(detail.info.rdns, detail.provider);
  });
  window.dispatchEvent(new Event("eip6963:requestProvider"));
}

// Other wallets also say `isMetaMask`, to work with sites written for it: none of them is taken for
// MetaMask itself.
const NOT_METAMASK = ["isBitKeep", "isBitgetWallet", "isTrust", "isTrustWallet", "isOkxWallet", "isRabby", "isBraveWallet", "isCoinbaseWallet", "isPhantom"];

/** The provider of a wallet this page names in its chooser (MetaMask, Trust Wallet, Bitget Wallet:
 * extension, or the app's own browser on a phone), or a wallet connected through AppKit, which holds
 * the rest (other extensions and wallet apps by QR code). */
export function providerFor(wallet) {
  const legacy = [window.ethereum, ...(window.ethereum?.providers || [])];
  const bitget = window.bitkeep?.ethereum || window.bitgetWallet?.ethereum
    || announced.get("com.bitget.web3")
    || legacy.find((provider) => provider?.isBitKeep || provider?.isBitgetWallet);
  const trust = announced.get("com.trustwallet.app") || window.trustwallet
    || legacy.find((provider) => provider?.isTrust || provider?.isTrustWallet);
  if (wallet === "bitget") return bitget;
  if (wallet === "trust") return trust;
  if (wallet === "metamask") return announced.get("io.metamask") || legacy.find((provider) =>
    provider?.isMetaMask && provider !== bitget && provider !== trust && !NOT_METAMASK.some((flag) => provider[flag]));
  if (wallet === REOWN) return reownProvider;
  return undefined;
}

/** Which wallet app this tab signs with, as the wallet says of itself: for the server's record of
 * how owners connect. Not a proof: any app can say anything. Null before one is chosen. */
export function walletAppName() {
  const saved = savedWallet();
  if (saved === REOWN) return reownAppName || "walletconnect";
  if (["metamask", "trust", "bitget"].includes(saved)) {
    const touch = typeof window.matchMedia === "function" && window.matchMedia("(pointer: coarse)").matches;
    return `${saved}-${touch ? "app" : "extension"}`;
  }
  return null;
}

export function selectWallet(wallet, provider, appName = null) {
  selected = provider;
  if (wallet === REOWN) {
    reownProvider = provider;
    if (appName) reownAppName = appName;
    markWalletApp(true);
  }
  try { sessionStorage.setItem(providerKey, wallet); } catch { /* still selected for this page */ }
}

export function getProvider() {
  let saved;
  try { saved = sessionStorage.getItem(providerKey); } catch { /* a fresh tab */ }
  const provider = selected || (saved ? providerFor(saved) : window.ethereum || providerFor("bitget"));
  if (!provider) throw new WalletError("NO_WALLET");
  if (saved) selected = provider;
  return provider;
}

/** The wallet this tab chose before, by name, or null. */
export function savedWallet() {
  try {
    return sessionStorage.getItem(providerKey);
  } catch {
    return null;
  }
}

/** Before the first `getProvider()` of a page: a tab connected through a wallet app gets its session
 * back, which takes a moment and the heavy module. Any other wallet is ready as it is. `reown` is
 * {projectId, testnet}, or null where that way of connecting is not offered. */
export async function readyWallet(reown) {
  if (savedWallet() !== REOWN || reownProvider || !reown) return;
  try {
    const { resumeReown, reownWalletName } = await import("./reown.js");
    const provider = await resumeReown(reown);
    if (provider) selectWallet(REOWN, provider, reownWalletName());
    else markWalletApp(false); // ended from the app's side
  } catch {
    // Without it the tab is simply not connected, and the reader connects again.
  }
}

/** What AppKit needs, from the server's settings: null when no project is configured. */
export function reownOptions(config) {
  return config && config.reown_project_id ? { projectId: config.reown_project_id, testnet: config.network !== "mainnet" } : null;
}

export function walletLink(wallet, path) {
  if (path.startsWith("/strategies/continue/") && path.endsWith("/test")) path += `/${wallet}`;
  if (wallet === "bitget") {
    const link = new URL("https://bkcode.vip/");
    link.searchParams.set("action", "dapp");
    link.searchParams.set("url", location.origin + path);
    return link.href;
  }
  if (wallet === "trust") {
    const link = new URL("https://link.trustwallet.com/open_url");
    link.searchParams.set("coin_id", "60"); // Ethereum's coin, which signs for Injective here
    link.searchParams.set("url", location.origin + path);
    return link.href;
  }
  return `https://link.metamask.io/dapp/${location.host}${path}`;
}

export function shortAddress(address) {
  return address ? `${address.slice(0, 6)}…${address.slice(-4)}` : "";
}

export async function connectWallet() {
  const provider = getProvider();
  let accounts;
  try {
    accounts = await provider.request({ method: "eth_requestAccounts" });
  } catch (error) {
    throw toWalletError(error, "CONNECT_REJECTED");
  }
  if (!accounts || accounts.length === 0) throw new WalletError("NO_ACCOUNT");
  return accounts[0];
}

export function providerDetail(error) {
  if (!error) return null;
  const code = typeof error.code === "number" || typeof error.code === "string" ? String(error.code).slice(0, 16) : "";
  const text = typeof error.message === "string" ? error.message.replace(/\s+/g, " ").trim().slice(0, DETAIL_CHARS) : "";
  return code || text ? { code, message: text } : null;
}

export function toWalletError(error, rejectedCode) {
  if (error && error.code === USER_REJECTED) return new WalletError(rejectedCode);
  if (error && error.code === REQUEST_PENDING) return new WalletError("REQUEST_PENDING", undefined, providerDetail(error));
  return new WalletError("WALLET_ERROR", error && error.message ? error.message : undefined, providerDetail(error));
}

export async function ensureEvmChain(evmChainId) {
  const provider = getProvider();
  const target = `0x${evmChainId.toString(16)}`;
  const current = await provider.request({ method: "eth_chainId" });
  if (current && parseInt(current, 16) === evmChainId) return;
  try {
    await provider.request({ method: "wallet_switchEthereumChain", params: [{ chainId: target }] });
  } catch (error) {
    throw toWalletError(error, "SWITCH_REJECTED");
  }
}

export async function personalSign(address, message) {
  const provider = getProvider();
  const hex = `0x${Array.from(new TextEncoder().encode(message), (byte) => byte.toString(16).padStart(2, "0")).join("")}`;
  try {
    return await provider.request({ method: "personal_sign", params: [hex, address] });
  } catch (error) {
    throw toWalletError(error, "SIGN_REJECTED");
  }
}

export async function signTypedData(address, typedData) {
  const provider = getProvider();
  try {
    return await provider.request({
      method: "eth_signTypedData_v4",
      params: [address, JSON.stringify(typedData)],
    });
  } catch (error) {
    throw toWalletError(error, "SIGN_REJECTED");
  }
}
