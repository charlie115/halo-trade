import { onWalletWait, touchScreen } from "./wallet.js";

// While the Bitget Wallet app (connected by its QR code, or handed over to from a phone's browser) is
// asked to approve something, a line at the top of the screen says where to look: this page shows no
// prompt of its own. After a while it adds what to do if nothing came. A request answered at once (the
// wallet app's own chain switch) shows nothing.
const SHOW_AFTER_MS = 600;
const LATE_MS = 30_000;
let mounted = false;

export function mountWalletWait(doc = document) {
  if (mounted || !doc || !doc.body) return;
  mounted = true;
  const bar = doc.createElement("div");
  bar.className = "wallet-wait";
  bar.setAttribute("role", "status");
  bar.hidden = true;
  const line = doc.createElement("p");
  const late = doc.createElement("p");
  late.className = "wallet-wait-late";
  late.hidden = true;
  bar.append(line, late);
  doc.body.append(bar);
  let showing = null;
  let lateness = null;
  onWalletWait((now) => {
    clearTimeout(showing);
    clearTimeout(lateness);
    if (!now) {
      bar.hidden = true;
      late.hidden = true;
      return;
    }
    showing = setTimeout(() => {
      line.textContent = touchScreen()
        ? "Approve it in the Bitget Wallet app, then come back here."
        : "Approve it in the Bitget Wallet app on your phone.";
      bar.hidden = false;
    }, SHOW_AFTER_MS);
    lateness = setTimeout(() => {
      late.textContent = "Nothing there? Open the Bitget Wallet app and look for the request.";
      late.hidden = false;
    }, LATE_MS);
  });
}
