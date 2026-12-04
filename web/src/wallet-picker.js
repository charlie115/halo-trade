import { getConfig } from "./api.js";
import { REOWN, forgetWalletApp, providerFor, reownOptions, selectWallet, walletAppConnected, walletLink } from "./wallet.js";

// The wallets HaloArena's site works with: MetaMask first, as the one to use; Trust Wallet and Bitget
// Wallet beside it; every other wallet (OKX, Binance, Coinbase and the rest, as an extension or an app
// by QR code) through AppKit below. The Trading Cup counts addresses, whichever app holds the key.
const wallets = [
  { id: "metamask", name: "MetaMask", install: "https://metamask.io/download/", recommended: true },
  { id: "trust", name: "Trust Wallet", install: "https://trustwallet.com/download" },
  { id: "bitget", name: "Bitget Wallet", install: "https://web3.bitget.com/en/wallet-download" },
];

// A real link on mobile keeps the app launch inside the user's tap. Opening the app never signs.
export function chooseWallet(path = location.pathname + location.search) {
  const dialog = document.createElement("dialog");
  dialog.className = "wallet-picker";
  dialog.setAttribute("aria-labelledby", "wallet-picker-title");
  const title = document.createElement("h2");
  title.id = "wallet-picker-title";
  title.textContent = "Choose your wallet";
  dialog.append(title);
  const mobile = window.matchMedia("(pointer: coarse), (max-width: 34rem)").matches;
  let offersAppLink = false;
  for (const wallet of wallets) {
    const provider = providerFor(wallet.id);
    const row = document.createElement(provider ? "button" : "a");
    row.className = "wallet-option";
    const name = document.createElement("b");
    name.textContent = wallet.name;
    if (wallet.recommended) {
      const tag = document.createElement("small");
      tag.className = "wallet-tag";
      tag.textContent = "Recommended";
      name.append(tag);
    }
    row.append(name);
    if (provider) {
      row.type = "button";
    } else {
      row.href = mobile ? walletLink(wallet.id, path) : wallet.install;
      if (mobile) offersAppLink = true;
      if (!mobile) {
        row.target = "_blank";
        row.rel = "noopener noreferrer";
      }
      const hint = document.createElement("span");
      hint.textContent = mobile ? "Open app ↗" : "Install ↗";
      row.append(hint);
    }
    // Extensions can finish injecting after the chooser opens.
    row.onclick = (event) => {
      const available = providerFor(wallet.id);
      if (available) {
        event.preventDefault();
        selectWallet(wallet.id, available);
        dialog.close("connected");
      }
    };
    dialog.append(row);
  }
  if (offersAppLink) {
    const copy = document.createElement("button");
    copy.type = "button";
    copy.className = "inline";
    copy.textContent = path.startsWith("/strategies/continue/") ? "Copy draft link" : "Copy page link";
    const feedback = document.createElement("p");
    feedback.setAttribute("role", "status");
    feedback.hidden = true;
    const manual = document.createElement("input");
    manual.readOnly = true;
    manual.hidden = true;
    manual.setAttribute("aria-label", "Link for your wallet browser");
    manual.value = location.origin + path;
    copy.onclick = async () => {
      feedback.hidden = false;
      try {
        await navigator.clipboard.writeText(manual.value);
        feedback.textContent = "Copied. Paste in your wallet browser.";
      } catch {
        feedback.textContent = "Copy this link into your wallet browser.";
        manual.hidden = false;
        manual.focus();
        manual.select();
      }
    };
    dialog.append(copy, feedback, manual);
  }
  const cancel = document.createElement("button");
  cancel.className = "inline";
  cancel.type = "button";
  cancel.textContent = "Cancel";
  cancel.onclick = () => dialog.close();
  dialog.append(cancel);
  document.body.append(dialog);
  // Every other wallet, from this browser: offered where the server names a Reown project. Its window
  // cannot show over this dialog, so the dialog closes first and hands over.
  let reown = null;
  getConfig().then((config) => {
    reown = reownOptions(config);
    if (!reown || !dialog.isConnected) return;
    const row = document.createElement("button");
    row.type = "button";
    row.className = "wallet-option";
    row.textContent = "Other wallets";
    const hint = document.createElement("span");
    hint.textContent = "OKX, Binance, QR code";
    row.append(hint);
    row.onclick = () => dialog.close(REOWN);
    cancel.before(row);
    if (!walletAppConnected()) return;
    // One wallet app at a time: the one connected before answers again unless it is let go first.
    hint.textContent = "Connected before";
    const other = document.createElement("button");
    other.type = "button";
    other.className = "inline";
    other.textContent = "Use another wallet app";
    other.onclick = async () => {
      other.disabled = true;
      await forgetWalletApp(reown).catch(() => {});
      hint.textContent = "OKX, Binance, QR code";
      other.remove();
    };
    cancel.before(other);
  }).catch(() => {});
  return new Promise((resolve) => {
    dialog.addEventListener("close", async () => {
      dialog.remove();
      if (dialog.returnValue !== REOWN || !reown) {
        resolve(dialog.returnValue === "connected");
        return;
      }
      try {
        const { connectReown, reownWalletName } = await import("./reown.js");
        const provider = await connectReown(reown);
        if (provider) selectWallet(REOWN, provider, reownWalletName());
        resolve(Boolean(provider));
      } catch {
        resolve(false);
      }
    }, { once: true });
    dialog.showModal();
  });
}
