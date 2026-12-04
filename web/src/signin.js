// Signing in with a wallet from a page other than the main one (a strategy's page), the same way the
// main page's first step does: the server's settings checked against this build, the message checked
// against this wallet and this site, then one signature. The sign-in is kept where the main page keeps
// it, in this tab, so going back there finds it.
import { api, getConfig } from "./api.js";
import { assertChallengeMatches, identityFor, verifyServerConfig } from "./guard.js";
import { connectWallet, personalSign, providerFor, selectWallet, useWalletPolicy, walletAppName } from "./wallet.js";
import { mountWalletWait } from "./wallet-wait.js";
import { chooseWallet } from "./wallet-picker.js";

export const SESSION_KEY = "halo-trade-session";

/** The sign-in this tab holds, or null when there is none or it has run out. */
export function savedSession() {
  try {
    const saved = JSON.parse(sessionStorage.getItem(SESSION_KEY) || "null");
    return saved && saved.eth && saved.session && saved.expires > Date.now() ? saved : null;
  } catch {
    return null;
  }
}

/** Forgets a sign-in the server no longer takes, so the next action asks the wallet again. */
export function forgetSession() {
  try {
    sessionStorage.removeItem(SESSION_KEY);
  } catch {
    // Nothing kept, nothing to forget.
  }
}

export async function signInHere(path, { resumedTrial = false } = {}) {
  const config = await getConfig();
  verifyServerConfig(config);
  useWalletPolicy(config);
  mountWalletWait();
  const hint = new URLSearchParams(location.search).get("wallet");
  const candidates = ["bitget"].filter((id) => !hint || id === hint);
  const available = resumedTrial ? candidates.filter((id) => providerFor(id)) : [];
  if (available.length === 1) selectWallet(available[0], providerFor(available[0]));
  else if (!await chooseWallet(path)) return null;
  const eth = await connectWallet();
  const info = await api.start(eth, "onboard");
  assertChallengeMatches(info, identityFor(eth), window.location.host, "onboard");
  const signature = await personalSign(eth, info.message);
  const proof = await api.verify(eth, signature, walletAppName());
  const saved = { eth, session: proof.session, expires: proof.expires_ms };
  try {
    sessionStorage.setItem(SESSION_KEY, JSON.stringify(saved));
  } catch {
    // Storage may be unavailable: the sign-in still holds for this page.
  }
  return saved;
}
