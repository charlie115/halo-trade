// The hourly round card (docs/ROUNDS.md): who calls what this hour, a countdown, joining once with a
// signature, and a pick a tap after that. The server takes the pick in order, opens the position with
// its own size and stop, and closes it at :50; this card only shows what the server reports.
//
// The pick token is kept in this browser for a day (localStorage), so a pick needs neither a new
// signature nor a connected wallet. It can open the round's position in its own wallet, nothing else.

import { ApiError } from "./api.js";

const POLL_MS = 5_000;
const MINE_POLL_MS = 10_000;
const LAST_KEY = "halo-rounds-last";
const tokenKey = (eth) => `halo-rounds:${eth}`;

const NAMES = { mio: "Mio", lobi: "Lobi" };

const ERRORS = {
  AGENT_RUNNING: "Your AI agent is on. Stop it first: the agent and the rounds never trade one wallet.",
  IN_ROUNDS: "This wallet is in the hourly rounds. Leave them before starting the AI agent.",
  PICKS_CLOSED: "Picks for this round are closed. The next round opens on the hour.",
  ALREADY_PICKED: "You already picked this round.",
  ROUND_FULL: "This round is full.",
  ROUNDS_FULL: "The rounds are full right now.",
  USERS_FULL: "HaloTrade is full right now.",
  POSITION_OPEN: "You still have an open position. It has to close first.",
  NOT_JOINED: "Join the rounds to pick.",
  ROUNDS_TOKEN_REQUIRED: "Your sign-in for the rounds has ended. Join again with one signature.",
  ROUNDS_OFF: "The rounds are not running right now.",
  GRANT_MISSING: "Allow trading access first (step 3 below).",
  NOT_INVITED: "This wallet is not on the invite list.",
  BALANCE_EMPTY: "Deposit USDC into your trading account first.",
  BELOW_MIN_DEPOSIT: "Your trading account holds less than the minimum.",
  OVER_MAX_DEPOSIT: "Your trading account holds more than the maximum. Withdraw the excess first.",
  OVER_CAP: "Your trading account holds more than the rounds allow. Withdraw the excess first.",
  USER_NOT_FOUND: "Finish the steps below first.",
  RATE_LIMITED: "Too many requests. Try again in a minute.",
  NETWORK: "The server cannot be reached. Try again.",
};

// Why a pick did not become a position, from the server's code.
const NOT_ENTERED = {
  DAILY_LOSS_LIMIT: "today's loss limit was reached",
  DRAWDOWN_LIMIT: "the account fell too far from its high",
  BALANCE_TOO_LOW: "the balance was too low",
  SIZE_TOO_SMALL: "the balance was too small for the market's minimum",
  OVER_CAP: "the balance was above the limit",
  BOOK_TOO_THIN: "the order book was too thin",
  MARKET_UNAVAILABLE: "the market could not be read",
  GRANT_MISSING: "trading access had ended",
  GRANTEE_LOW_GAS: "HaloTrade's signer was low on fees",
  AGENT_RUNNING: "your AI agent was on",
  POSITION_OPEN: "a position was still open",
  PAUSED: "trading was paused",
  WINDOW_USED: "an order had already gone out this quarter hour",
  TOO_LATE: "the line did not reach you by :20",
  LEFT: "you left the rounds",
  CHAIN_REJECTED: "the order did not fill",
  SIGNER_BUSY: "HaloTrade's signer was busy",
  INTERNAL: "something went wrong on our side",
};

const STATUS = {
  queued: "In line to enter",
  entering: "Entering",
  entered: "In the round",
  closing: "Closing",
  closed: "Closed",
  missed: "Missed",
  refused: "Not entered",
  not_filled: "Did not fill",
};

function read(key) {
  try {
    return JSON.parse(localStorage.getItem(key) || "null");
  } catch {
    return null;
  }
}

function write(key, value) {
  try {
    if (value === null) localStorage.removeItem(key);
    else localStorage.setItem(key, JSON.stringify(value));
  } catch { /* Private windows: the token lasts as long as this page does. */ }
}

const pad = (n) => String(n).padStart(2, "0");

function countdown(ms) {
  const total = Math.max(0, Math.ceil(ms / 1000));
  return `${Math.floor(total / 60)}:${pad(total % 60)}`;
}

function utcClock(ms) {
  const d = new Date(ms);
  return `${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())} UTC`;
}

function usd(value, signed = false) {
  const n = Number(value);
  if (!Number.isFinite(n)) return "";
  const text = `$${Math.abs(n).toFixed(2)}`;
  if (!signed) return text;
  return n > 0 ? `+${text}` : n < 0 ? `−${text}` : text;
}

function pct(value) {
  const n = Number(value);
  if (!Number.isFinite(n)) return "";
  return `${n > 0 ? "+" : n < 0 ? "−" : ""}${Math.abs(n).toFixed(2)}%`;
}

const SIDE = (side) => (side === "long" ? "LONG" : "SHORT");

// Each character's line: fixed words around the server's numbers, never text from elsewhere.
function line(who, round) {
  const move = pct(round.basis_pct);
  if (who === "mio") return `Last hour ${move}. I ride it: ${SIDE(round.mio_side)}.`;
  return `Last hour ${move}. It turns here: ${SIDE(round.lobi_side)}.`;
}

/**
 * @param {object} deps
 * @param {HTMLElement} deps.root  the card
 * @param {object} deps.api  `roundsNow`, `roundsJoin`, `roundsPick`, `roundsMe`, `roundsLeave`
 * @param {() => object} deps.context  the page's wallet: { config, eth, verified, userStatus, ready }
 * @param {(action: string) => Promise<string>} deps.sign  the wallet's signature of the server's `action` statement
 * @param {() => Promise<void>} deps.ensureWallet  creates the wallet on the server if this is its first use
 * @param {() => void} deps.changed  the page should read its own state again
 * @param {(error: Error) => string} deps.describe  the page's words for a wallet or server error
 */
export function createRounds({ root, api, context, sign, ensureWallet, changed, describe }) {
  const $ = (id) => root.querySelector(`#${id}`);
  const view = { now: null, skew: 0, mine: null, busy: false, error: "", timer: null, polls: 0, mineFor: null, ticker: null, faces: {} };

  function holder() {
    const { eth } = context();
    if (eth) {
      const saved = read(tokenKey(eth));
      return saved && saved.expires > Date.now() ? { eth, ...saved } : { eth, token: null };
    }
    const last = read(LAST_KEY);
    if (!last) return null;
    const saved = read(tokenKey(last));
    return saved && saved.expires > Date.now() ? { eth: last, ...saved } : null;
  }

  function forget(eth) {
    write(tokenKey(eth), null);
    if (read(LAST_KEY) === eth) write(LAST_KEY, null);
    view.mine = null;
  }

  function showError(error) {
    if (!error) {
      view.error = "";
    } else if (error instanceof ApiError && ERRORS[error.code]) {
      view.error = ERRORS[error.code];
      if (error.code === "ROUNDS_TOKEN_REQUIRED") {
        const who = holder();
        if (who) forget(who.eth);
      }
    } else {
      view.error = describe(error);
    }
    render();
  }

  async function loadFaces() {
    try {
      const response = await fetch("/img/characters.json");
      if (!response.ok) return;
      const { characters } = await response.json();
      for (const who of ["mio", "lobi"]) {
        const icon = characters?.find((c) => c.id === who)?.icon;
        if (typeof icon === "string" && icon.startsWith(`/img/${who}/`)) view.faces[who] = icon;
      }
      render();
    } catch { /* The names are enough without the faces. */ }
  }

  async function refreshNow() {
    try {
      const now = await api.roundsNow();
      view.now = now;
      view.skew = now.now_ms - Date.now();
    } catch {
      // The card keeps what it had; the next poll tries again.
    }
    render();
  }

  async function refreshMine() {
    const who = holder();
    if (!who || !who.token) {
      view.mine = null;
      render();
      return;
    }
    try {
      view.mine = await api.roundsMe(who.eth, who.token);
    } catch (error) {
      if (error instanceof ApiError && error.code === "ROUNDS_TOKEN_REQUIRED") forget(who.eth);
    }
    render();
  }

  async function onJoin() {
    if (view.busy) return;
    view.busy = true;
    showError(null);
    try {
      await ensureWallet();
      const signature = await sign("rounds");
      const { eth } = context();
      const joined = await api.roundsJoin(eth, signature);
      write(tokenKey(eth), { token: joined.token, expires: joined.expires_ms - view.skew });
      write(LAST_KEY, eth);
      await refreshMine();
      changed();
    } catch (error) {
      showError(error);
    } finally {
      view.busy = false;
      render();
    }
  }

  async function onPick(side) {
    const who = holder();
    const round = view.now && view.now.round;
    if (view.busy || !who || !who.token || !round) return;
    view.busy = true;
    showError(null);
    try {
      await api.roundsPick(who.eth, who.token, round.id, side);
      await Promise.all([refreshNow(), refreshMine()]);
    } catch (error) {
      showError(error);
    } finally {
      view.busy = false;
      render();
    }
  }

  async function onLeave() {
    const who = holder();
    if (view.busy || !who || !who.token) return;
    view.busy = true;
    showError(null);
    try {
      await api.roundsLeave(who.eth, who.token);
      forget(who.eth);
      changed();
    } catch (error) {
      showError(error);
    } finally {
      view.busy = false;
      render();
    }
  }

  function currentPick() {
    const round = view.now && view.now.round;
    const picks = (view.mine && view.mine.picks) || [];
    return round ? picks.find((p) => p.round_id === round.id) || null : null;
  }

  function renderDuel(round) {
    for (const who of ["mio", "lobi"]) {
      const card = $(`rounds-${who}`);
      const side = round ? round[`${who}_side`] : null;
      card.dataset.side = side || "";
      const face = card.querySelector("img");
      if (view.faces[who] && face.getAttribute("src") !== view.faces[who]) {
        face.src = view.faces[who];
        face.hidden = false;
      }
      card.querySelector("[data-call]").textContent = side ? SIDE(side) : "…";
      card.querySelector("[data-line]").textContent = round ? line(who, round) : "";
      const won = round && round.winner === who;
      card.classList.toggle("won", Boolean(won));
    }
  }

  function phaseText(round, now) {
    if (!view.now || !view.now.on) return "";
    if (!round) {
      if (view.now.due_now) return "The round is opening…";
      return view.now.next_starts_ms ? `Next round at ${utcClock(view.now.next_starts_ms)}` : "No round is scheduled.";
    }
    if (round.phase === "picking") return `Picks close in ${countdown(round.picks_close_ms - now)}`;
    if (round.phase === "running") return `Positions close at :50 · in ${countdown(round.close_ms - now)}`;
    if (round.phase === "closing") return `Closing · next round in ${countdown(round.ends_ms - now)}`;
    return "";
  }

  function renderMine(pick) {
    const mine = view.mine;
    const box = $("rounds-mine");
    box.hidden = !mine;
    if (!mine) return;
    const now = $("rounds-now");
    if (!pick) {
      now.textContent = "";
    } else {
      const parts = [`You picked ${SIDE(pick.side)}`, STATUS[pick.status] || pick.status];
      if (pick.entry_price && (pick.status === "entered" || pick.status === "closing")) parts.push(`in at ${usd(pick.entry_price)}, stop ${usd(pick.stop_price)}`);
      if (mine.position && (pick.status === "entered" || pick.status === "closing")) parts.push(`now ${usd(mine.position.unrealized_pnl_usd, true)}`);
      if (pick.status === "closed" && pick.pnl_usd !== null) parts.push(`${usd(pick.pnl_usd, true)}${pick.close_reason === "stop" ? " (stop)" : ""}`);
      if ((pick.status === "refused" || pick.status === "not_filled" || pick.status === "missed") && pick.code) parts.push(NOT_ENTERED[pick.code] || pick.code);
      now.textContent = parts.join(" · ");
    }
    const list = $("rounds-history");
    list.replaceChildren(
      ...mine.picks
        .filter((p) => !pick || p.round_id !== pick.round_id)
        .slice(0, 8)
        .map((p) => {
          const item = document.createElement("li");
          const when = utcClock(p.round_id * 3_600_000);
          const result = p.status === "closed" && p.pnl_usd !== null ? usd(p.pnl_usd, true) : STATUS[p.status] || p.status;
          item.textContent = `${when} · ${SIDE(p.side)} · ${result}`;
          item.dataset.tone = p.status === "closed" && p.pnl_usd !== null ? (Number(p.pnl_usd) >= 0 ? "up" : "down") : "";
          return item;
        }),
    );
    const totals = mine.totals || {};
    $("rounds-totals").textContent = totals.rounds ? `Last ${totals.rounds} closed: ${totals.wins} won · ${usd(totals.pnl_usd, true)}` : "";
  }

  function renderRecent() {
    const list = $("rounds-recent");
    const recent = (view.now && view.now.recent) || [];
    const tally = (view.now && view.now.tally) || {};
    $("rounds-tally").textContent = view.now && view.now.on ? `Mio ${tally.mio || 0} – ${tally.lobi || 0} Lobi` : "";
    list.replaceChildren(
      ...recent.slice(0, 8).map((r) => {
        const item = document.createElement("li");
        const won = r.winner ? (r.winner === "draw" ? "draw" : `${NAMES[r.winner]} won`) : "no result";
        item.textContent = `${utcClock(r.starts_ms)} · ${r.move_pct === null ? "" : `${pct(r.move_pct)} · `}${won}`;
        item.dataset.winner = r.winner || "";
        return item;
      }),
    );
  }

  function render() {
    const ctx = context();
    const config = ctx.config;
    const on = Boolean(config && config.rounds && config.rounds.on && view.now && view.now.on);
    root.hidden = !on;
    if (!on) return;
    const now = Date.now() + view.skew;
    const round = view.now.round;
    renderDuel(round);
    $("rounds-phase").textContent = phaseText(round, now);
    $("rounds-count").textContent = round ? `${round.picks.long} long · ${round.picks.short} short${round.phase === "picking" ? ` · ${round.seats_left} seats left` : ""}` : "";

    const who = holder();
    const joined = Boolean(who && who.token && view.mine && view.mine.member && view.mine.member.active);
    const pick = currentPick();
    const picking = Boolean(round && round.phase === "picking");
    const canPick = joined && picking && !pick;
    for (const side of ["long", "short"]) {
      const button = $(`rounds-${side}`);
      button.hidden = !canPick;
      button.disabled = view.busy;
      const caller = round && round.mio_side === side ? "Mio" : "Lobi";
      button.textContent = `${SIDE(side)} with ${caller}`;
    }

    const size = config.rounds.size_mult;
    const stop = `${Number(config.rounds.stop_pct) * 100}%`;
    let note = "";
    const join = $("rounds-join");
    join.hidden = true;
    if (!joined) {
      note = `Pick long or short between :00 and :10. Your position is ${size}× your balance, with a stop ${stop} away, and closes at :50. Join once with a signature; each pick after that is one tap.`;
      if (!ctx.eth) {
        note += " Connect your wallet below to join.";
      } else if (ctx.userStatus === "active") {
        note = ERRORS.AGENT_RUNNING;
      } else if (ctx.verified && ctx.ready) {
        join.hidden = false;
        join.disabled = view.busy;
      } else {
        note += " Finish the steps below to join.";
      }
    } else if (!picking && !pick) {
      note = "Picks open on the hour.";
    }
    $("rounds-note").textContent = note;
    $("rounds-note").hidden = !note;
    $("rounds-leave").hidden = !joined;
    $("rounds-leave").disabled = view.busy;
    const error = $("rounds-error");
    error.textContent = view.error;
    error.hidden = !view.error;
    renderMine(pick);
    renderRecent();
  }

  // One loop: the round every few seconds, this wallet's picks every other time.
  function schedule() {
    clearTimeout(view.timer);
    view.timer = setTimeout(async () => {
      view.polls = (view.polls || 0) + 1;
      await Promise.all([refreshNow(), view.polls % (MINE_POLL_MS / POLL_MS) === 0 ? refreshMine() : null]);
      schedule();
    }, document.hidden ? POLL_MS * 6 : POLL_MS);
  }

  $("rounds-join").addEventListener("click", onJoin);
  $("rounds-long").addEventListener("click", () => onPick("long"));
  $("rounds-short").addEventListener("click", () => onPick("short"));
  $("rounds-leave").addEventListener("click", onLeave);

  return {
    async start() {
      const config = context().config;
      if (!config || !config.rounds || !config.rounds.on) return;
      loadFaces();
      await Promise.all([refreshNow(), refreshMine()]);
      view.ticker = setInterval(render, 1000);
      schedule();
    },
    // The page's wallet changed: read this wallet's picks.
    sync() {
      render();
      const who = holder();
      if (who && who.token && (!view.mine || view.mineFor !== who.eth)) {
        view.mineFor = who.eth;
        refreshMine();
      }
    },
  };
}
