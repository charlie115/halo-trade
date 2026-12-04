import { getConfig } from "./api.js";
import { REOWN, forgetWalletApp, providerFor, qrOnly, reownOptions, selectWallet, useWalletPolicy, walletAppConnected, walletLink } from "./wallet.js";

// Bitget Wallet only: the Trading Cup counts one Bitget Wallet address per person, from sign-up to payout.
const BITGET = { id: "bitget", name: "Bitget Wallet", install: "https://web3.bitget.com/en/wallet-download" };

export const ONLY_BITGET = "Only Bitget Wallet works here. Scan the code with the Bitget Wallet app.";

/** Connects Bitget Wallet; resolves true once a wallet is chosen. On a computer (with the server's
 * Reown project and the extension off, wallet.qrOnly) it goes straight to the QR code for the Bitget
 * Wallet app; elsewhere a chooser offers the app's own browser, the app through WalletConnect, or
 * the extension where it is allowed. `notice` is a line shown above the choices: why they came back. */
export async function chooseWallet(path = location.pathname + location.search, notice = "") {
  let config = null;
  try {
    config = await getConfig();
  } catch {
    // Without the server's settings only what is in this browser is offered.
  }
  useWalletPolicy(config);
  const reown = reownOptions(config);
  if (qrOnly(config) && !notice) return throughApp(path, reown);
  return pick(path, notice, reown, qrOnly(config));
}

/** AppKit, opened at Bitget Wallet's own QR code (or, on a phone, its hand-over to the app). Another
 * wallet app can still scan the code: it is let go, and the choice comes back saying why. */
async function throughApp(path, reown) {
  try {
    const { connectReown, disconnectReown, isBitget, reownWalletName } = await import("./reown.js");
    const provider = await connectReown(reown, { wallet: "bitget" });
    if (!provider) return false;
    const name = reownWalletName();
    if (!isBitget(name)) {
      await disconnectReown(reown);
      await forgetWalletApp(reown).catch(() => {});
      return chooseWallet(path, ONLY_BITGET);
    }
    selectWallet(REOWN, provider, name);
    return true;
  } catch {
    return false;
  }
}

// A real link on mobile keeps the app launch inside the user's tap. Opening the app never signs.
function pick(path, notice, reown, qr) {
  const dialog = document.createElement("dialog");
  dialog.className = "wallet-picker";
  dialog.setAttribute("aria-labelledby", "wallet-picker-title");
  const title = document.createElement("h2");
  title.id = "wallet-picker-title";
  title.textContent = "Connect Bitget Wallet";
  dialog.append(title);
  if (notice) {
    const note = document.createElement("p");
    note.className = "wallet-notice";
    note.setAttribute("role", "alert");
    note.textContent = notice;
    dialog.append(note);
  }
  const mobile = window.matchMedia("(pointer: coarse), (max-width: 34rem)").matches;
  let offersAppLink = false;
  // The app's own browser on a phone, or the extension where it is allowed. Never on a computer
  // that connects by the QR code only.
  if (!qr) {
    const provider = providerFor(BITGET.id);
    const row = document.createElement(provider ? "button" : "a");
    row.className = "wallet-option";
    // On a phone the link opens this page inside the app: said as that, not as the wallet's name, so
    // it cannot be mistaken for the row below that stays in this browser.
    row.textContent = !provider && mobile ? "Open HaloTrade in Bitget Wallet" : BITGET.name;
    if (provider) {
      row.type = "button";
    } else {
      row.href = mobile ? walletLink(BITGET.id, path) : BITGET.install;
      if (mobile) offersAppLink = true;
      if (!mobile) {
        row.target = "_blank";
        row.rel = "noopener noreferrer";
      }
      const hint = document.createElement("span");
      hint.textContent = mobile ? "Recommended ↗" : "Install ↗";
      row.append(hint);
    }
    // Extensions can finish injecting after the chooser opens.
    row.onclick = (event) => {
      const available = providerFor(BITGET.id);
      if (available) {
        event.preventDefault();
        selectWallet(BITGET.id, available);
        dialog.close("connected");
      }
    };
    dialog.append(row);
  }
  if (offersAppLink) {
    const copy = document.createElement("button");
    copy.type = "button";
    copy.className = "inline";
    copy.textContent = path.startsWith("/strategies/continue/") ? "Or copy the draft link" : "Or copy the link";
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
  // The Bitget Wallet app from this browser, through WalletConnect: offered where the server names a
  // Reown project. Its window cannot show over this dialog, so the dialog closes first and hands over.
  if (reown) {
    const row = document.createElement("button");
    row.type = "button";
    row.className = "wallet-option";
    row.textContent = mobile ? "Connect from this browser" : "Bitget Wallet app";
    const hint = document.createElement("span");
    const usual = mobile ? "Uses WalletConnect" : "Scan a QR code";
    hint.textContent = usual;
    row.append(hint);
    row.onclick = () => dialog.close(REOWN);
    dialog.append(row);
    if (walletAppConnected()) {
      // One wallet app at a time: the one connected before answers again unless it is let go first.
      hint.textContent = "Connected before";
      const other = document.createElement("button");
      other.type = "button";
      other.className = "inline";
      other.textContent = "Use another wallet app";
      other.onclick = async () => {
        other.disabled = true;
        await forgetWalletApp(reown).catch(() => {});
        hint.textContent = usual;
        other.remove();
      };
      dialog.append(other);
    }
  }
  // Where to sign, once, in small print here rather than above the first button on the page.
  const host = document.createElement("p");
  host.className = "wallet-host";
  host.textContent = `Sign only on ${location.host}.`;
  dialog.append(cancel, host);
  document.body.append(dialog);
  return new Promise((resolve) => {
    dialog.addEventListener("close", async () => {
      dialog.remove();
      if (dialog.returnValue !== REOWN || !reown) resolve(dialog.returnValue === "connected");
      else resolve(await throughApp(path, reown));
    }, { once: true });
    dialog.showModal();
  });
}
