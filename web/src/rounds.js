// Battle Mio, the hourly round card (docs/ROUNDS.md): Mio's call, each viewer riding with her or fading
// her, Lobi's commentary, the live score of Mio's side, the crowd's split, a countdown, joining once with a
// signature, and a pick a tap after that. The server takes the
// pick in order, opens the position with its own size and stop, and closes it at :50; this card only
// shows what the server reports. The characters' words are the server's: a model's, checked there, or
// its fixed lines. "Listen" plays them in the characters' voices, one recording shared by every viewer.
//
// The pick token is kept in this browser for a day (localStorage), so a pick needs neither a new
// signature nor a connected wallet. It can open the round's position in its own wallet, nothing else.

import { ApiError } from "./api.js";

const POLL_MS = 5_000;
const MINE_POLL_MS = 10_000;
const LAST_KEY = "halo-rounds-last";
const LANG_KEY = "halo-rounds-lang";
const tokenKey = (eth) => `halo-rounds:${eth}`;

const NAMES = { mio: "Mio", lobi: "Lobi" };
const AT = { open: ":00", m20: ":20", m30: ":30", m40: ":40", close: ":50" };
const OTHER_LANG = { en: "한국어", ko: "English" };

const ERRORS = {
  AGENT_RUNNING: "Your AI agent is on. Stop it first: the agent and the rounds never trade one wallet.",
  IN_ROUNDS: "This wallet is in the hourly rounds. Leave them before starting the AI agent.",
  PICKS_CLOSED: "Picks for this round are closed. The next round opens on the hour.",
  ALREADY_PICKED: "You already picked this round.",
  ROUND_FULL: "This round is full.",
  ROUNDS_FULL: "The rounds are full right now.",
  USERS_FULL: "HaloTrade is full right now.",
  POSITION_OPEN: "Your agent is in a trade right now, so this round is skipped. Catch the next one.",
  NOT_JOINED: "Join the rounds to pick.",
  ROUNDS_TOKEN_REQUIRED: "Your sign-in for the rounds has ended. Join again with one signature.",
  ROUNDS_OFF: "The rounds are not running right now.",
  GRANT_MISSING: "Finish setup below first.",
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
  POSITION_OPEN: "your agent was in a trade",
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

// In the viewer's own time, as the dashboard writes it.
function clock(ms) {
  const d = new Date(ms);
  return `${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

// Money as the rest of the site writes it: "51,210.50 USDC".
function usd(value, signed = false) {
  const n = Number(value);
  if (!Number.isFinite(n)) return "";
  const text = `${Math.abs(n).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })} USDC`;
  if (!signed) return text;
  return n > 0 ? `+${text}` : n < 0 ? `−${text}` : text;
}

function pct(value) {
  const n = Number(value);
  if (!Number.isFinite(n)) return "";
  return `${n > 0 ? "+" : n < 0 ? "−" : ""}${Math.abs(n).toFixed(2)}%`;
}

const SIDE = (side) => (side === "long" ? "LONG" : "SHORT");

// A round from before the server kept its lines: fixed words around its numbers.
function line(who, round) {
  const move = pct(round.basis_pct);
  if (who === "mio") return `Last hour ${move}. I ride it: ${SIDE(round.mio_side)}.`;
  return `Last hour ${move}. It turns here: ${SIDE(round.lobi_side)}.`;
}

function firstLang() {
  const saved = read(LANG_KEY);
  if (saved === "en" || saved === "ko") return saved;
  const agent = read("halo-agent-lang"); // the chat's spoken language, when only that one was chosen
  if (agent === "en" || agent === "ko") return agent;
  return String(navigator.language || "").toLowerCase().startsWith("ko") ? "ko" : "en";
}

const lineKey = (roundId, l, lang) => `${roundId}:${l.slot}:${l.seq}:${lang}`;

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
  const view = {
    now: null, skew: 0, mine: null, busy: false, error: "", timer: null, polls: 0, mineFor: null, ticker: null, faces: {},
    lang: firstLang(), listen: false, heard: new Set(), queue: [], playing: null, audio: null, gen: 0, feedSig: "",
  };
  const textOf = (l) => (view.lang === "ko" ? l.ko : l.en);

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
      queueNew();
    } catch {
      // The card keeps what it had; the next poll tries again.
    }
    render();
  }

  // ---------------------------------------------------------------- the characters' voices
  function lines() {
    const round = view.now && view.now.round;
    return round && Array.isArray(round.lines) ? round.lines : [];
  }

  // Whether this viewer may hear the lines: the server can speak them, to anyone, or to this wallet
  // (HALO_VOICE_WALLETS: the team's, whose status says `voice`).
  function canHear() {
    return Boolean(view.now && view.now.voice && (view.now.voice_open !== false || context().voice === true));
  }

  // Lines not yet heard go into the queue, in the order they were said.
  function queueNew() {
    const round = view.now && view.now.round;
    if (!view.listen || !round || !canHear()) return;
    for (const l of lines()) {
      const key = lineKey(round.id, l, view.lang);
      if (view.heard.has(key)) continue;
      view.heard.add(key);
      view.queue.push({ round: round.id, ...l });
    }
    pump();
  }

  // One line at a time. `gen` changes when the listener stops or switches language, so a line still
  // on its way from the server is dropped rather than played over the next.
  async function pump() {
    if (view.playing || !view.listen) return;
    const next = view.queue.shift();
    if (!next) return;
    const gen = view.gen;
    view.playing = next;
    render();
    try {
      const spoken = await api.roundsVoice(next.round, next.slot, next.seq, view.lang, context().who || null);
      if (gen !== view.gen) return;
      if (spoken.audio && view.audio) {
        const audio = view.audio;
        audio.src = `data:${spoken.audio.mime};base64,${spoken.audio.base64}`;
        await new Promise((done) => {
          audio.onended = done;
          audio.onerror = done;
          audio.onpause = done;
          audio.play().catch(done);
        });
      }
    } catch { /* A line that cannot be said stays text; the next one goes on. */ }
    if (gen !== view.gen) return;
    view.playing = null;
    render();
    pump();
  }

  function stopVoice() {
    view.gen += 1;
    view.queue = [];
    if (view.audio) view.audio.pause();
    view.playing = null;
  }

  function onListen() {
    view.listen = !view.listen;
    if (!view.listen) {
      stopVoice();
      render();
      return;
    }
    // Made inside the tap, so the browser lets the card play what comes later.
    if (!view.audio) view.audio = new Audio();
    const round = view.now && view.now.round;
    const said = lines();
    if (round && said.length) {
      // The latest moment is played now; what came before counts as heard.
      const latest = said[said.length - 1].slot;
      for (const l of said) {
        const key = lineKey(round.id, l, view.lang);
        if (l.slot === latest) view.heard.delete(key);
        else view.heard.add(key);
      }
    }
    queueNew();
    render();
  }

  function onLang() {
    setLang(view.lang === "ko" ? "en" : "ko");
    window.dispatchEvent(new CustomEvent("halo-lang", { detail: view.lang })); // the agent's chat follows
  }

  // One language for the page: this switch and the chat's spoken language set each other.
  function setLang(lang) {
    if (lang === view.lang) return;
    view.lang = lang;
    write(LANG_KEY, view.lang);
    stopVoice();
    const round = view.now && view.now.round;
    if (round) for (const l of lines()) view.heard.add(lineKey(round.id, l, view.lang));
    view.feedSig = "";
    render();
  }

  function playOne(l) {
    const round = view.now && view.now.round;
    if (!round || !canHear()) return;
    if (!view.audio) view.audio = new Audio();
    if (!view.listen) view.listen = true;
    stopVoice();
    view.queue.push({ round: round.id, ...l });
    pump();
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

  function rodeWith(pick, round) {
    return Boolean(pick && round && pick.side === round.mio_side);
  }

  function renderDuel(round, pick, joined) {
    const opening = Boolean(!round && view.now && view.now.due_now);
    const said = Object.fromEntries(lines().filter((l) => l.slot === "open").map((l) => [l.speaker, l]));
    const card = $("rounds-mio");
    const side = round ? round.mio_side : null;
    card.dataset.side = side || "";
    const face = card.querySelector("img");
    if (view.faces.mio && face.getAttribute("src") !== view.faces.mio) {
      face.src = view.faces.mio;
      face.hidden = false;
    }
    card.querySelector("[data-call]").textContent = side ? SIDE(side) : "…";
    let words = "";
    if (said.mio) words = textOf(said.mio);
    else if (round) words = line("mio", round);
    else if (opening) words = view.lang === "ko" ? "차트 보는 중" : "Reading the market";
    card.querySelector("[data-line]").textContent = words;
    card.dataset.thinking = opening ? "1" : "";
    card.classList.toggle("speaking", Boolean(view.playing && view.playing.speaker === "mio"));
    const conf = card.querySelector("[data-conf]");
    const sure = round && round.call && round.call.source === "ai" ? Number(round.call.confidence) : 0;
    conf.hidden = !(sure >= 1 && sure <= 5);
    if (!conf.hidden) {
      conf.textContent = "●".repeat(sure) + "○".repeat(5 - sure);
      conf.title = `Mio's own confidence: ${sure} of 5`;
      conf.setAttribute("aria-label", conf.title);
    }
    card.classList.toggle("won", Boolean(round && round.winner === "mio"));

    // The viewer's side of the battle.
    const you = $("rounds-you");
    const rode = rodeWith(pick, round);
    you.dataset.stance = pick ? (rode ? "ride" : "fade") : "";
    you.dataset.side = pick ? pick.side : "";
    you.classList.toggle("won", Boolean(round && pick && ((rode && round.winner === "mio") || (!rode && round.winner === "lobi"))));
    $("rounds-you-pick").textContent = pick ? `${rode ? "Riding with Mio" : "Fading Mio"} · ${SIDE(pick.side)}` : "";
    let hint = "";
    if (!pick && round && round.phase === "picking") hint = joined ? "Ride with her or fade her." : "Join to take her on.";
    else if (!pick && round) hint = "Sitting this one out.";
    else if (!round) hint = "The next call comes on the hour.";
    $("rounds-you-line").textContent = hint;
  }

  // Mio's side since :10, live: how far ahead or behind, as a tug of war. Final once judged.
  function renderScore(round) {
    const box = $("rounds-score");
    const from = round && round.pick_mark ? Number(round.pick_mark) : null;
    const judged = round && round.close_mark ? Number(round.close_mark) : null;
    const live = typeof context().markNow === "function" ? context().markNow() : null;
    const to = judged ?? (Number.isFinite(live) ? live : null);
    box.hidden = !(round && from && to && (round.phase === "running" || round.phase === "closing" || round.phase === "done"));
    if (box.hidden) return;
    const move = ((to - from) / from) * 100;
    const mio = round.mio_side === "long" ? move : -move;
    const share = Math.max(4, Math.min(96, 50 + mio * 100)); // ±0.46% fills the bar
    $("rounds-bar-mio").style.width = `${share}%`;
    box.dataset.lead = Math.abs(mio) < 0.005 ? "even" : mio > 0 ? "mio" : "fade";
    const amount = `${mio >= 0 ? "+" : "−"}${Math.abs(mio).toFixed(2)}%`;
    const lead = box.dataset.lead === "even" ? "Dead even since :10" : box.dataset.lead === "mio" ? `Mio's side leads, ${amount}` : `The faders lead: Mio's side ${amount}`;
    $("rounds-score-text").textContent = judged ? `${lead.replace("leads", "won").replace("The faders lead", "The faders won")} at :50` : `${lead} since :10`;
  }

  // How the viewers split: with Mio or against her.
  function renderCrowd(round) {
    const box = $("rounds-crowd");
    const picks = round ? round.picks || {} : {};
    const ride = round ? Number(picks[round.mio_side] || 0) : 0;
    const fade = round ? Number(picks[round.mio_side === "long" ? "short" : "long"] || 0) : 0;
    const total = ride + fade;
    box.hidden = !total;
    if (!total) return;
    const share = Math.round((ride / total) * 100);
    $("rounds-split-ride").style.width = `${share}%`;
    $("rounds-crowd-text").textContent = `${share}% ride with Mio · ${100 - share}% fade her · ${total} in`;
  }

  // The moment the round is judged, for the viewer who played it.
  function renderResult(round, pick) {
    const box = $("rounds-result");
    const outcome = round && pick && view.mine && view.mine.battles ? view.mine.battles[String(round.id)] : null;
    const text = { beat: "You beat Mio.", with: "You won with Mio.", lost: "Mio got you this time. Next hour.", draw: "A draw this round." }[outcome] || "";
    box.hidden = !text;
    box.dataset.outcome = outcome || "";
    box.textContent = text;
  }

  // What the two said after :00, oldest first. Rebuilt only when the words or the language change.
  function renderFeed(round) {
    const list = $("rounds-feed");
    const later = lines().filter((l) => l.slot !== "open" || l.speaker === "lobi");
    const playing = view.playing ? `${view.playing.slot}:${view.playing.seq}` : "";
    const sig = `${round ? round.id : ""}|${view.lang}|${later.map((l) => `${l.slot}:${l.seq}`).join(",")}|${Object.keys(view.faces).length}`;
    list.dataset.voice = canHear() ? "1" : "";
    if (sig !== view.feedSig) {
      view.feedSig = sig;
      list.replaceChildren(
        ...later.map((l) => {
          const item = document.createElement("li");
          item.dataset.speaker = l.speaker;
          item.dataset.key = `${l.slot}:${l.seq}`;
          const face = document.createElement("img");
          face.alt = "";
          if (view.faces[l.speaker]) face.src = view.faces[l.speaker];
          else face.hidden = true;
          const bubble = document.createElement("div");
          bubble.className = "rounds-bubble";
          const name = document.createElement("b");
          name.textContent = NAMES[l.speaker];
          const at = document.createElement("time");
          at.textContent = AT[l.slot] || "";
          const words = document.createElement("p");
          words.textContent = textOf(l);
          bubble.append(name, at, words);
          bubble.addEventListener("click", () => playOne(l));
          item.append(face, bubble);
          return item;
        }),
      );
    }
    for (const item of list.children) item.classList.toggle("speaking", item.dataset.key === playing);
  }

  function renderTools() {
    $("rounds-lang").textContent = OTHER_LANG[view.lang];
    $("rounds-lang").setAttribute("aria-label", view.lang === "ko" ? "Show Mio and Lobi in English" : "Show Mio and Lobi in Korean");
    const listen = $("rounds-listen");
    listen.hidden = !canHear();
    listen.setAttribute("aria-pressed", String(view.listen));
    listen.textContent = view.listen ? "Listening" : "Listen";
  }

  function phaseText(round, now) {
    if (!view.now || !view.now.on) return "";
    if (!round) {
      if (view.now.due_now) return "Mio is making her call";
      return view.now.next_starts_ms ? `Next round at ${clock(view.now.next_starts_ms)}` : "No round is scheduled.";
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
          const when = clock(p.round_id * 3_600_000);
          const result = p.status === "closed" && p.pnl_usd !== null ? usd(p.pnl_usd, true) : STATUS[p.status] || p.status;
          const stance = p.mio_side ? (p.side === p.mio_side ? "rode" : "faded") : "";
          const outcome = { beat: " · beat Mio", with: " · won with Mio" }[(mine.battles || {})[String(p.round_id)]] || "";
          item.textContent = `${when} · ${stance ? `${stance} · ` : ""}${SIDE(p.side)} · ${result}${outcome}`;
          item.dataset.tone = p.status === "closed" && p.pnl_usd !== null ? (Number(p.pnl_usd) >= 0 ? "up" : "down") : "";
          return item;
        }),
    );
    const totals = mine.totals || {};
    $("rounds-totals").textContent = totals.rounds ? `Last ${totals.rounds} closed: ${totals.wins} won · ${usd(totals.pnl_usd, true)}` : "";
    const battle = mine.battle || {};
    const volume = Number(battle.volume_usd);
    $("rounds-record").textContent = battle.played
      ? `You beat Mio ${battle.beat_mio}× · won with her ${battle.won_with_mio}× · ${battle.played} played${volume > 0 ? ` · ${Math.round(volume).toLocaleString("en-US")} USDC traded on Injective` : ""}`
      : "";
  }

  function renderRecent() {
    const list = $("rounds-recent");
    const recent = (view.now && view.now.recent) || [];
    const tally = (view.now && view.now.tally) || {};
    const record = (view.now && view.now.record) || {};
    const run = Number(record.streak) || 0;
    const streak = run >= 2 ? ` · Mio ${run} in a row` : run <= -2 ? ` · faders ${-run} in a row` : "";
    $("rounds-tally").textContent = view.now && view.now.on ? `Mio ${tally.mio || 0} – ${tally.lobi || 0} faders${streak}` : "";
    list.replaceChildren(
      ...recent.slice(0, 8).map((r) => {
        const item = document.createElement("li");
        const won = r.winner ? { draw: "draw", mio: "Mio won", lobi: "faders won" }[r.winner] || "no result" : "no result";
        item.textContent = `${clock(r.starts_ms)} · ${r.move_pct === null ? "" : `${pct(r.move_pct)} · `}${won}`;
        item.dataset.winner = r.winner || "";
        return item;
      }),
    );
  }

  function renderBoards() {
    const boards = view.boards;
    const box = $("rounds-boards");
    box.hidden = !boards || (!boards.hunters.length && !boards.crew.length);
    if (box.hidden) return;
    for (const [key, id] of [["hunters", "rounds-board-hunters"], ["crew", "rounds-board-crew"]]) {
      $(id).replaceChildren(
        ...boards[key].map((row) => {
          const item = document.createElement("li");
          item.textContent = `${row.wallet} · ${row.wins}`;
          return item;
        }),
      );
    }
  }

  async function refreshBoards() {
    try {
      const body = await api.roundsBoard();
      view.boards = { hunters: body.hunters || [], crew: body.crew || [] };
    } catch {
      // A board that cannot be read is left as it was.
    }
    renderBoards();
  }

  function render() {
    const ctx = context();
    const config = ctx.config;
    const on = Boolean(config && config.rounds && config.rounds.on && view.now && view.now.on);
    root.hidden = !on;
    if (!on) return;
    const now = Date.now() + view.skew;
    const round = view.now.round;
    const who = holder();
    const joined = Boolean(who && who.token && view.mine && view.mine.member && view.mine.member.active);
    const pick = currentPick();
    renderTools();
    renderDuel(round, pick, joined);
    renderScore(round);
    renderCrowd(round);
    renderFeed(round);
    renderResult(round, pick);
    $("rounds-phase").textContent = phaseText(round, now);
    $("rounds-count").textContent = round && round.phase === "picking" ? `${round.seats_left} seats left` : "";

    const picking = Boolean(round && round.phase === "picking");
    const canPick = joined && picking && !pick;
    for (const side of ["long", "short"]) {
      const button = $(`rounds-${side}`);
      button.hidden = !canPick;
      button.disabled = view.busy;
      const ride = Boolean(round && round.mio_side === side);
      button.textContent = ride ? `Ride with Mio · ${SIDE(side)}` : `Fade Mio · ${SIDE(side)}`;
      button.dataset.stance = ride ? "ride" : "fade";
      button.style.order = ride ? "0" : "1";
    }

    const size = config.rounds.size_mult;
    const stop = `${Number(config.rounds.stop_pct) * 100}%`;
    let note = "";
    const join = $("rounds-join");
    join.hidden = true;
    if (!joined) {
      note = `Every hour Mio calls long or short. Ride with her or fade her between :00 and :10. Your position is ${size}× your balance, with a stop ${stop} away, and closes at :50. Join once with a signature; each pick after that is one tap.`;
      if (!ctx.eth) {
        note += " Connect your wallet below to join.";
      } else if (ctx.verified && ctx.ready) {
        if (ctx.userStatus === "active") note += " Your agent keeps running: it sits out while your round position is open.";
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
  $("rounds-lang").addEventListener("click", onLang);
  window.addEventListener("halo-lang", (event) => setLang(event.detail === "ko" ? "ko" : "en"));
  $("rounds-listen").addEventListener("click", onListen);

  return {
    async start() {
      const config = context().config;
      if (!config || !config.rounds || !config.rounds.on) return;
      loadFaces();
      await Promise.all([refreshNow(), refreshMine(), refreshBoards()]);
      view.ticker = setInterval(render, 1000);
      view.boardTimer = setInterval(refreshBoards, 5 * 60_000);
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
