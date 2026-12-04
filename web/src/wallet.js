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

// On a computer Bitget Wallet's browser extension is not used once the server says so and the app
// can be reached by its QR code instead (config `wallet_extension`, `reown_project_id`): the team's
// decision of 12-04, the extension not working with the Bitget Wallet app. On a touch screen the
// injected provider is the app's own browser, which stays.
let extensionOff = false;

export const touchScreen = () => typeof window.matchMedia === "function" && window.matchMedia("(pointer: coarse)").matches;

/** Whether a computer must connect through the app's QR code: from the server's settings. */
export function qrOnly(config, touch = touchScreen()) {
  return !touch && Boolean(reownOptions(config)) && !config.wallet_extension;
}

/** Applies the server's settings before any provider is looked for. */
export function useWalletPolicy(config) {
  extensionOff = qrOnly(config);
}

/** The provider of a wallet this page works with: Bitget Wallet's (its app's own browser, or the
 * extension where that is allowed), or a wallet app's through AppKit. No other injected wallet is
 * ever used, whatever `window.ethereum` holds. */
export function providerFor(wallet) {
  const legacy = [window.ethereum, ...(window.ethereum?.providers || [])];
  // Bitget has gone by several names; Injective's own wallet code looks for all of these.
  const bitget = window.bitkeep?.ethereum || window.bitgetWallet?.ethereum
    || announced.get("com.bitget.web3") || announced.get("com.bitget.wallet")
    || legacy.find((provider) => provider?.isBitKeep || provider?.isBitgetWallet || provider?.isBitGet);
  if (wallet === "bitget") return extensionOff ? undefined : bitget;
  if (wallet === REOWN) return reownProvider;
  return undefined;
}

/** Which wallet app this tab signs with, as the wallet says of itself: for the server's record of
 * how owners connect. Not a proof: any app can say anything. Null before one is chosen. */
export function walletAppName() {
  const saved = savedWallet();
  if (saved === REOWN) return reownAppName || "walletconnect";
  if (saved === "bitget") return touchScreen() ? "bitget-app" : "bitget-extension";
  return null;
}

// A wallet app connected through AppKit is asked on a phone (or in another app), with nothing on this
// screen: while it is asked to approve something, listeners are told (wallet-wait.js says where to
// look). Reads such as eth_chainId ask the owner nothing.
const ASKS_OWNER = new Set([
  "eth_requestAccounts", "personal_sign", "eth_signTypedData_v4", "eth_sendTransaction", "wallet_switchEthereumChain", "wallet_addEthereumChain",
]);
const waitListeners = new Set();
let asking = 0;

/** `listener(true)` when a wallet app starts being asked, `listener(false)` once nothing is asked of it. */
export function onWalletWait(listener) {
  waitListeners.add(listener);
  return () => waitListeners.delete(listener);
}

function tellWaiting(now) {
  for (const listener of waitListeners) {
    try {
      listener(now);
    } catch {
      // A listener's trouble is its own.
    }
  }
}

function watched(provider) {
  if (!provider || provider.haloWatched) return provider;
  return new Proxy(provider, {
    get(target, prop) {
      if (prop === "haloWatched") return true;
      if (prop === "request") {
        return async (args) => {
          if (!ASKS_OWNER.has(args && args.method)) return target.request(args);
          asking += 1;
          if (asking === 1) tellWaiting(true);
          try {
            return await target.request(args);
          } finally {
            asking -= 1;
            if (asking === 0) tellWaiting(false);
          }
        };
      }
      const value = Reflect.get(target, prop, target);
      return typeof value === "function" ? value.bind(target) : value;
    },
  });
}

export function selectWallet(wallet, provider, appName = null) {
  if (wallet === REOWN) provider = watched(provider);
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
  const provider = selected || providerFor(saved === REOWN ? REOWN : "bitget");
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
    const { disconnectReown, isBitget, resumeReown, reownWalletName } = await import("./reown.js");
    const provider = await resumeReown(reown);
    const name = provider ? reownWalletName() : null;
    if (provider && isBitget(name)) selectWallet(REOWN, provider, name);
    else {
      if (provider) await disconnectReown(reown); // a wallet app from before this site was Bitget-only
      markWalletApp(false); // or ended from the app's side
    }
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
  const link = new URL("https://bkcode.vip/");
  link.searchParams.set("action", "dapp");
  link.searchParams.set("url", location.origin + path);
  return link.href;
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

// The chains Injective's own transactions are signed for (onboarding.NETWORKS). A wallet that has
// never been told of one (the testnet's Sepolia is not in every wallet's list) is offered it once,
// and asked to move to it if adding it did not.
const SIGNING_CHAINS = {
  1: { chainName: "Ethereum", rpcUrls: ["https://ethereum-rpc.publicnode.com"], blockExplorerUrls: ["https://etherscan.io"], nativeCurrency: { name: "Ether", symbol: "ETH", decimals: 18 } },
  11155111: { chainName: "Sepolia", rpcUrls: ["https://ethereum-sepolia-rpc.publicnode.com"], blockExplorerUrls: ["https://sepolia.etherscan.io"], nativeCurrency: { name: "Sepolia Ether", symbol: "ETH", decimals: 18 } },
};

export async function ensureEvmChain(evmChainId) {
  const provider = getProvider();
  const target = `0x${evmChainId.toString(16)}`;
  const onTarget = async () => {
    const current = await provider.request({ method: "eth_chainId" });
    return Boolean(current) && parseInt(current, 16) === evmChainId;
  };
  if (await onTarget()) return;
  try {
    await provider.request({ method: "wallet_switchEthereumChain", params: [{ chainId: target }] });
  } catch (error) {
    // A no, or a prompt already open, is the answer. Anything else may be a chain the wallet does not
    // know: wallets do not all answer that with EIP-3085's 4902.
    const known = SIGNING_CHAINS[evmChainId];
    if (!known || error?.code === USER_REJECTED || error?.code === REQUEST_PENDING) throw toWalletError(error, "SWITCH_REJECTED");
    try {
      await provider.request({ method: "wallet_addEthereumChain", params: [{ chainId: target, ...known }] });
      if (!(await onTarget())) await provider.request({ method: "wallet_switchEthereumChain", params: [{ chainId: target }] });
    } catch (inner) {
      throw toWalletError(inner, "SWITCH_REJECTED");
    }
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
