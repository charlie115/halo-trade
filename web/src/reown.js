// Every wallet the chooser does not name: other browser extensions, and wallet apps, which AppKit
// reaches by a QR code on a computer or a hand-over to the app on a phone. It brings back a provider
// that speaks the same EIP-1193 this page already uses with an extension. Set up as HaloArena's site
// has it (the same pinned packages, the same features switched off, extensions included), with one
// difference: its usage analytics are off. (It still tells Reown that it started and that a wallet
// connected: AppKit sends those two whatever the switch says.) Heavy, so it is loaded only when
// chosen, or when this tab was connected this way before.
import { createAppKit } from "@reown/appkit";
import { WagmiAdapter } from "@reown/appkit-adapter-wagmi";
import { arbitrum, arbitrumSepolia, base, baseSepolia, bsc, mainnet, sepolia } from "@reown/appkit/networks";

import mark from "./assets/mark.svg";

const RESUME_MS = 6_000; // how long a tab that was connected waits for its session to come back
const NAMESPACE = "eip155";
// The wallets this site's own chooser names come first in AppKit's list too, then OKX and Binance.
// Their ids are Reown's own, from its public wallet list (read 2026-12-04).
const METAMASK = "c57ca95b47569778a828d19178114f4db188b89b763c899ba0be274e97267d96";
const TRUST_WALLET = "4622a2b2d6af1c9844944291e5e7351a6aa24cd7b23099efac1b2fd875da31a0";
const BITGET_WALLET = "38f5d18bd8522c244bdd70cb4a68e0e718865155811c043f052fb9f1c51de662";
const OKX_WALLET = "971e689d0a5be527bac79629b4ee9b925e82208e5168b733496a09c0faed0709";
const BINANCE_WALLET = "8a0ee50d1f22f6651afcae7eb4253e52a3310b90af5daef78a8c4929a9bb99d4";

let kit = null;

// The first network is the one Injective's own transactions are signed for (onboarding.NETWORKS);
// the rest are where USDC can be brought from (bridge.SOURCES).
const networksFor = (testnet) => (testnet ? [sepolia, arbitrumSepolia, baseSepolia] : [mainnet, arbitrum, base, bsc]);

function start({ projectId, testnet }) {
  if (kit) return kit;
  const networks = networksFor(testnet);
  const adapter = new WagmiAdapter({ projectId, networks, ssr: false });
  kit = createAppKit({
    adapters: [adapter],
    networks,
    defaultNetwork: networks[0],
    projectId,
    // The address a wallet shows and Reown's Verify checks: this page's own, whatever host serves it.
    // The icon is this site's mark, at the address this build serves it from.
    metadata: { name: "HaloTrade", description: "An AI trading agent on Injective", url: window.location.origin, icons: [new URL(mark, window.location.origin).href] },
    themeMode: document.documentElement.dataset.theme === "light" ? "light" : "dark",
    themeVariables: { "--w3m-accent": "#eb6a33", "--w3m-border-radius-master": "1px" },
    featuredWalletIds: [METAMASK, TRUST_WALLET, BITGET_WALLET, OKX_WALLET, BINANCE_WALLET],
    // Browser extensions too, as on HaloArena's site: OKX, Binance, Rabby, Coinbase's and the rest,
    // each as it announces itself (EIP-6963). Not Coinbase's own SDK: its smart wallet cannot sign
    // Injective's transactions, which need a key's own signature.
    enableInjected: true,
    enableEIP6963: true,
    enableCoinbase: false,
    features: { analytics: false, email: false, socials: false, swaps: false, onramp: false, send: false, receive: false, history: false },
  });
  return kit;
}

const connected = (app) => (app.getIsConnectedState() ? app.getProvider(NAMESPACE) || null : null);

/** The connected wallet app's own name, or null. */
export function reownWalletName() {
  const info = kit ? kit.getWalletInfo(NAMESPACE) : null;
  return info && typeof info.name === "string" ? info.name.slice(0, 40) : null;
}

/** Opens AppKit and resolves with the connected wallet's provider, or null when it is closed without one.
 * A session this browser still holds is used as it is, with nothing opened. */
export async function connectReown(options) {
  const app = start(options);
  try {
    await app.ready();
  } catch {
    // Not ready is not connected: the window below says what is wrong.
  }
  return new Promise((resolve) => {
    let settled = false;
    let stopProviders = () => {};
    let stopState = () => {};
    let opened = false;
    const finish = (provider) => {
      if (settled) return;
      settled = true;
      stopProviders();
      stopState();
      // A session that comes back while the window is open would leave it open with nothing to
      // choose, so it is closed here. After a fresh connection AppKit has closed it already.
      if (provider && opened) Promise.resolve(app.close()).catch(() => {});
      resolve(provider);
    };
    stopProviders = app.subscribeProviders(() => {
      const provider = connected(app);
      if (provider) finish(provider);
    });
    stopState = app.subscribeState((state) => {
      if (state.open) opened = true;
      // Closed again: with a wallet if one connected just before, with nothing if the reader backed out.
      else if (opened) setTimeout(() => finish(connected(app)), 0);
    });
    const already = connected(app);
    if (already) finish(already);
    else app.open({ view: "Connect" }).catch(() => finish(null));
  });
}

/** A tab that was connected through AppKit: its provider once the session is back, or null if it is gone. */
export function resumeReown(options) {
  const app = start(options);
  return new Promise((resolve) => {
    let stop = () => {};
    const timer = setTimeout(() => {
      stop();
      resolve(connected(app));
    }, RESUME_MS);
    stop = app.subscribeProviders(() => {
      const provider = connected(app);
      if (!provider) return;
      clearTimeout(timer);
      stop();
      resolve(provider);
    });
    const already = connected(app);
    if (already) {
      clearTimeout(timer);
      stop();
      resolve(already);
    }
  });
}

/** Ends the session with the wallet app. Never throws: the point is to end up disconnected. */
export async function disconnectReown(options) {
  if (!kit && !options) return;
  try {
    const app = kit || start(options);
    await app.ready();
    await app.disconnect(NAMESPACE);
  } catch {
    // A session already broken has nothing left to end.
  }
}
