// The backtest lab at /lab: operators sign in with a wallet on the lab's list, then move between
// studies, a new study, a study's views, one run's replay and a comparison of two runs.

import { chooseWallet } from "./wallet-picker.js";
import { bindThemeToggle } from "./theme-toggle.js";
import { connectWallet, personalSign, shortAddress } from "./wallet.js";
import { current, errorText, lab, remember, whenSignedOut } from "./lab/api.js";
import { mountCompare } from "./lab/compare.js";
import { clear, h } from "./lab/dom.js";
import { mountNewStudy } from "./lab/new-study.js";
import { mountShadow } from "./lab/shadow.js";
import { mountRun, mountStudies, mountStudy } from "./lab/studies.js";

const COMPARE_KEY = "halo-lab-compare";
const main = document.getElementById("lab-main");
const nav = document.getElementById("lab-nav");
const who = document.getElementById("lab-who");
let unmount = () => {};
let prefill = null;
let picked = loadPicked();

function loadPicked() {
  try {
    const saved = JSON.parse(sessionStorage.getItem(COMPARE_KEY) || "[]");
    return Array.isArray(saved) ? saved.filter(Number.isInteger).slice(0, 2) : [];
  } catch {
    return [];
  }
}

const actions = {
  newStudy(given) {
    prefill = given;
    go("#/new");
  },
  compare(a, b) {
    go(`#/compare?a=${a}&b=${b}`);
  },
  openRun(id) {
    go(`#/run/${id}`);
  },
  compareSelection(next) {
    if (next) {
      picked = next;
      try {
        sessionStorage.setItem(COMPARE_KEY, JSON.stringify(next));
      } catch {
        // Storage is blocked: the pick lasts for this page only.
      }
    }
    return picked;
  },
};

function go(hash) {
  if (location.hash === hash) route();
  else location.hash = hash;
}

function leave() {
  unmount();
  unmount = () => {};
}

function setNav(section) {
  nav.hidden = false;
  for (const link of nav.querySelectorAll("a")) {
    if (link.dataset.section === section) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
}

function route() {
  leave();
  if (!current()) {
    showLogin();
    return;
  }
  const [path, query] = (location.hash || "#/").slice(1).split("?");
  const parts = path.split("/").filter(Boolean);
  const id = Number(parts[1]);
  window.scrollTo(0, 0);
  if (parts[0] === "new") {
    setNav("new");
    const given = prefill;
    prefill = null;
    unmount = mountNewStudy(main, given, go);
  } else if (parts[0] === "study" && Number.isInteger(id)) {
    setNav("studies");
    unmount = mountStudy(main, id, parts[2], go, actions);
  } else if (parts[0] === "run" && Number.isInteger(id)) {
    setNav("studies");
    unmount = mountRun(main, id);
  } else if (parts[0] === "shadow") {
    setNav("shadow");
    unmount = mountShadow(main);
  } else if (parts[0] === "compare") {
    setNav("compare");
    const q = new URLSearchParams(query || "");
    const a = Number(q.get("a")) || picked[0] || null;
    const b = Number(q.get("b")) || picked[1] || null;
    unmount = mountCompare(main, a, b);
  } else {
    setNav("studies");
    unmount = mountStudies(main, go);
  }
}

function showWho(address) {
  clear(
    who,
    h("span", { class: "wallet-chip", title: address, text: shortAddress(address) }),
    h("button", {
      type: "button",
      class: "lab-small",
      text: "Sign out",
      onclick: async () => {
        await lab.logout().catch(() => {});
        remember(null);
        showLogin("Signed out.");
      },
    }),
  );
  who.hidden = false;
}

const SIGN_IN_ERRORS = {
  NO_WALLET: "Open your wallet and try again.",
  NO_ACCOUNT: "The wallet has no account to sign with.",
  CONNECT_REJECTED: "The wallet did not connect. Nothing changed.",
  SIGN_REJECTED: "The signature was declined. Nothing changed.",
  NOT_OPERATOR: "This wallet is not on the lab's list of operators.",
  BAD_SIGNATURE: "The signature did not match this wallet. Try again.",
  NONCE_INVALID: "The sign-in request expired. Try again.",
};

function showLogin(message) {
  leave();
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
      const challenge = await lab.start(address);
      const signature = await personalSign(address, challenge.message);
      remember(await lab.login(address, signature));
      showWho(address);
      route();
    } catch (error) {
      status.textContent = SIGN_IN_ERRORS[error.code] || errorText(error);
      status.hidden = false;
      button.disabled = false;
    }
  });
  clear(
    main,
    h(
      "section",
      { class: "lab-panel lab-login" },
      h("h1", { text: "Backtest lab" }),
      h("p", { class: "lab-lede", text: "Replays of the strategies' rules on years of past prices, with the checks that tell an edge from luck. For HaloTrade's operators." }),
      h("p", { text: "Sign in with a wallet on the lab's list. Signing costs no gas and gives the lab no access to funds: it can read past prices and queue research, nothing more." }),
      button,
      status,
    ),
  );
}

whenSignedOut(() => showLogin("The lab session ended. Sign in again."));
bindThemeToggle();
window.addEventListener("hashchange", route);

(async () => {
  const live = current();
  if (!live) {
    showLogin();
    return;
  }
  try {
    const me = await lab.me();
    showWho(me.eth_address);
    route();
  } catch (error) {
    if (error.status !== 401) showLogin(errorText(error));
  }
})();
