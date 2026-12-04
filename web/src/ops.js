// The operations page at /ops: operators sign in with a wallet on the lab's list, then read the
// service's state in seven panels. Read-only: nothing here changes anything on the server.
// Every panel is read on its own, so one that fails says so and the others still show.

import { chooseWallet } from "./wallet-picker.js";
import { bindThemeToggle } from "./theme-toggle.js";
import { connectWallet, personalSign } from "./wallet.js";
import { clear, h } from "./lab/dom.js";
import { current, errorText, ops, remember, whenSignedOut } from "./ops/api.js";
import * as m from "./ops/model.js";
import { RENDER, cell } from "./ops/panels.js";

const REFRESH_MS = 30_000;
const PANELS = [
  ["users", "Users", "Who signed up, who holds a slot, and with which wallet app."],
  ["money", "Money", "Balances and positions, deposits and withdrawals, and USDC brought from other chains."],
  ["agents", "Agent health", "Decisions, skips and failures, the one signer and its transactions."],
  ["server-key", "Server key", "The grantee's INJ for gas, and the fees it pays for owners."],
  ["spend", "AI and voice", "Model calls and tokens per lane, and speech, against their daily caps."],
  ["rounds", "Hourly rounds", "Members, picks per round against the seats, fills and misses."],
  ["alerts", "Alerts and backups", "Alerts, the watcher, the chain stream and the app database's copies."],
];

const main = document.getElementById("ops-main");
const nav = document.getElementById("ops-nav");
const who = document.getElementById("ops-who");
const data = {};
let timer = null;
let stripEl = null;
let stampEl = null;

function stop() {
  if (timer) clearInterval(timer);
  timer = null;
}

function showWho(address) {
  clear(who,
    h("span", { class: "wallet-chip", title: address, text: m.short(address) }),
    h("button", {
      type: "button", class: "lab-small", text: "Sign out",
      onclick: async () => {
        await ops.logout().catch(() => {});
        remember(null);
        showLogin("Signed out.");
      },
    }));
  who.hidden = false;
}

const SIGN_IN_ERRORS = {
  NO_WALLET: "Open your wallet and try again.",
  NO_ACCOUNT: "The wallet has no account to sign with.",
  CONNECT_REJECTED: "The wallet did not connect. Nothing changed.",
  SIGN_REJECTED: "The signature was declined. Nothing changed.",
  NOT_OPERATOR: "This wallet is not on the list of operators.",
  BAD_SIGNATURE: "The signature did not match this wallet. Try again.",
  NONCE_INVALID: "The sign-in request expired. Try again.",
};

function showLogin(message) {
  stop();
  nav.hidden = true;
  who.hidden = true;
  const status = h("p", { class: "lab-error", role: "alert", hidden: !message, text: message || "" });
  const button = h("button", { type: "button", class: "primary", text: "Connect a wallet and sign in" });
  button.addEventListener("click", async () => {
    if (!await chooseWallet()) return;
    button.disabled = true;
    status.hidden = true;
    try {
      const address = await connectWallet();
      const challenge = await ops.start(address);
      const signature = await personalSign(address, challenge.message);
      remember(await ops.login(address, signature));
      showWho(address);
      showBoard();
    } catch (error) {
      status.textContent = SIGN_IN_ERRORS[error.code] || errorText(error);
      status.hidden = false;
      button.disabled = false;
    }
  });
  clear(main, h("section", { class: "lab-panel lab-login" },
    h("h1", { text: "Operations" }),
    h("p", { class: "lab-lede", text: "The service as it runs: wallets, money, the agents, the server key, model and voice spend, the hourly rounds, alerts and backups." }),
    h("p", { text: "Sign in with a wallet on the operators' list, the same as the backtest lab. Signing costs no gas. This page only reads: it can change nothing." }),
    button, status));
}

function panelShell([name, title, lede]) {
  return h("section", { class: `lab-panel ops-panel ops-${name}`, id: name, "aria-labelledby": `${name}-title`, dataset: { panel: name } },
    h("h2", { id: `${name}-title` }, h("span", { text: title }), h("small", { class: "ops-stamp", text: "reading…" })),
    h("p", { class: "lab-note ops-lede", text: lede }),
    h("div", { class: "ops-body", "aria-busy": "true" }));
}

function drawStrip() {
  if (!stripEl) return;
  const tiles = m.strip({ agents: data.agents, alerts: data.alerts, users: data.users, key: data["server-key"], money: data.money });
  clear(stripEl, tiles.map((t) => cell(t.label, t.value, t.level, t.hint)));
}

async function load(name) {
  const section = document.getElementById(name);
  if (!section) return;
  const body = section.querySelector(".ops-body");
  const stamp = section.querySelector(".ops-stamp");
  try {
    const d = await ops.panel(name);
    data[name] = d;
    clear(body, RENDER[name](d, d.as_of_ms));
    body.removeAttribute("aria-busy");
    section.classList.remove("ops-failed");
    stamp.textContent = `as of ${m.clock(d.as_of_ms)}`;
  } catch (error) {
    if (error.status === 401) return; // whenSignedOut shows the sign-in
    section.classList.add("ops-failed");
    stamp.textContent = "not read";
    body.removeAttribute("aria-busy");
    const old = body.querySelector(".ops-panel-error");
    if (old) old.remove();
    body.prepend(h("p", { class: "lab-error ops-panel-error", role: "status", text: errorText(error) }));
  }
}

async function refresh() {
  await Promise.all(PANELS.map(([name]) => load(name)));
  drawStrip();
  if (stampEl) stampEl.textContent = `Read at ${m.clock(Date.now())}. Every ${REFRESH_MS / 1000} s while this tab is open.`;
}

function showBoard() {
  stop();
  nav.hidden = false;
  stripEl = h("div", { class: "lab-kpis ops-strip", role: "status", "aria-live": "polite" });
  stampEl = h("span", { class: "lab-note", text: "Reading…" });
  const again = h("button", { type: "button", class: "lab-small", text: "Refresh now", onclick: () => refresh() });
  clear(main,
    h("div", { class: "lab-head ops-head" }, h("h1", { text: "Operations" }), h("div", { class: "ops-refresh" }, stampEl, again)),
    stripEl,
    h("div", { class: "ops-grid" }, PANELS.map(panelShell)),
  );
  refresh();
  timer = setInterval(() => {
    if (document.visibilityState === "visible") refresh();
  }, REFRESH_MS);
}

whenSignedOut(() => showLogin("The session ended. Sign in again."));
bindThemeToggle();
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "visible" && timer) refresh();
});

(async () => {
  if (!current()) {
    showLogin();
    return;
  }
  try {
    const me = await ops.me();
    showWho(me.eth_address);
    showBoard();
  } catch (error) {
    if (error.status !== 401) showLogin(errorText(error));
  }
})();
