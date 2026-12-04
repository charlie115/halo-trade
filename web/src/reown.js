// A wallet app the browser cannot reach by itself: a phone's own browser, or a computer with no
// extension. Reown's AppKit shows the QR code or hands over to the app and brings back a provider
// that speaks the same EIP-1193 this page already uses with an extension. Set up as HaloArena's
// site has it (the same pinned packages, the same features switched off), with two differences:
// this page reaches browser extensions itself, so AppKit offers only what goes through
// WalletConnect, and its usage analytics are off. (It still tells Reown that it started and that
// a wallet connected: AppKit sends those two whatever the switch says.) Heavy, so it is loaded
// only when chosen, or when this tab was connected this way before.
import { createAppKit } from "@reown/appkit";
// AppKit's own list of wallets, read for Bitget Wallet's entry, so its window can open at that
// wallet's QR code. The same single copy AppKit uses (package.json's overrides keep it one).
import { ApiController } from "@reown/appkit-controllers";
import { WagmiAdapter } from "@reown/appkit-adapter-wagmi";
import { arbitrum, arbitrumSepolia, base, baseSepolia, bsc, mainnet, sepolia } from "@reown/appkit/networks";

import mark from "./assets/mark.svg";

const RESUME_MS = 6_000; // how long a tab that was connected waits for its session to come back
const NAMESPACE = "eip155";
// Bitget Wallet only: AppKit lists it alone (its id is Reown's own, from its public wallet list). Its
// QR code can still be scanned by any wallet app, so the name the app gives is checked after it connects.
const BITGET_WALLET = "38f5d18bd8522c244bdd70cb4a68e0e718865155811c043f052fb9f1c51de662";
const BITGET_NAME = /bitget/i;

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
    featuredWalletIds: [BITGET_WALLET],
    includeWalletIds: [BITGET_WALLET],
    allWallets: "HIDE", // its search lists only the one wallet anyway
    enableInjected: false,
    enableEIP6963: false,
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

/** Whether the connected wallet app is Bitget Wallet, by the name it gives. */
export const isBitget = (name) => BITGET_NAME.test(String(name || ""));

/** Bitget Wallet's entry in Reown's wallet list, or null where that list cannot be read. Without its
 * extension's names and links: AppKit would otherwise offer a "Browser" tab, and with the extension
 * installed open at it, where the app's QR code (a phone: the hand-over to the app) is meant. */
async function bitgetListing() {
  try {
    if (!ApiController.state.featured.some((wallet) => wallet.id === BITGET_WALLET)) await ApiController.fetchFeaturedWallets();
  } catch {
    // Unreadable: AppKit's own first window still lists it.
  }
  const listing = ApiController.state.featured.find((wallet) => wallet.id === BITGET_WALLET);
  return listing ? { ...listing, rdns: null, injected: null, desktop_link: null, webapp_link: null } : null;
}

/** Opens AppKit and resolves with the connected wallet's provider, or null when it is closed without one.
 * With `wallet: "bitget"` it opens at Bitget Wallet's own QR code (on a phone, its hand-over to the
 * app) instead of AppKit's list. A session this browser still holds is used as it is, with nothing opened. */
export async function connectReown(options, { wallet = null } = {}) {
  const app = start(options);
  try {
    await app.ready();
  } catch {
    // Not ready is not connected: the window below says what is wrong.
  }
  const listing = wallet === "bitget" && !connected(app) ? await bitgetListing() : null;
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
    else app.open(listing ? { view: "ConnectingWalletConnect", data: { wallet: listing } } : { view: "Connect" }).catch(() => finish(null));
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
