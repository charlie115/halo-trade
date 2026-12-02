// Everything that talks to window.ethereum.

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

export function getProvider() {
  const provider = window.ethereum;
  if (!provider) throw new WalletError("NO_WALLET");
  return provider;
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
