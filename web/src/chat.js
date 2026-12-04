// The chat panel: the owner asks their agent how it is doing and for changes to its settings.
// The agent can explain and propose. A proposal is a card; only the wallet's signature applies it.
// Every string from the server or the model is written as text, never as markup.

import { fieldsFor, stable } from "./tune.js";
import { fillWithSupport } from "./support.js";

const MAX_CHARS = 2000;
const LOW_LEFT = 5; // "3 messages left today" shows below this many

const $ = (id) => document.getElementById(id);

function node(tag, className, text) {
  const el = document.createElement(tag);
  if (className) el.className = className;
  if (text !== undefined && text !== null) el.textContent = text;
  return el;
}

const shown = (field) => {
  const option = field.options.find((item) => item.value === field.value);
  return option ? option.label : String(field.value);
};

/**
 * What a proposal changes, one row per setting: `[{label, from, to}]`. Null when it cannot be laid
 * out (settings this page does not know), so the card falls back to the line the wallet will show.
 * On a change of strategy only the rows both strategies have are compared. No DOM here.
 */
export function proposalRows(proposal, specFor, nameFor) {
  try {
    const before = proposal.from;
    const rows = [];
    if (before.preset !== proposal.preset) rows.push({ label: "Strategy", from: nameFor(before.preset), to: nameFor(proposal.preset) });
    const was = new Map(fieldsFor(specFor(before.preset), before.tuning).map((field) => [field.id, field]));
    fieldsFor(specFor(proposal.preset), proposal.tuning).forEach((field) => {
      const old = was.get(field.id);
      if (!old) return;
      const from = shown(old);
      const to = shown(field);
      if (from !== to) rows.push({ label: field.label, from, to });
    });
    return rows.length ? rows : null;
  } catch {
    return null;
  }
}

/** True while the settings a proposal started from are still the ones in force. */
export function stillCurrent(proposal, current) {
  if (!current || !current.tuning) return true; // nothing to compare against: the wallet message still shows every setting
  return current.preset === proposal.from.preset && stable(current.tuning) === stable(proposal.from.tuning);
}

const CARD_NOTES = {
  stale: "Replaced by a newer proposal.",
  outdated: "Your settings changed after this was proposed. Ask again.",
  dismissed: "Dismissed. Nothing changed.",
};

export function createChat(host) {
  const els = {
    ask: $("ask"),
    askForm: $("ask-form"),
    askInput: $("ask-input"),
    askSend: $("ask-send"),
    launch: $("chat-launch"),
    panel: $("chat"),
    sub: $("chat-sub"),
    close: $("chat-close"),
    size: $("chat-size"),
    log: $("chat-log"),
    chips: $("chat-chips"),
    form: $("chat-form"),
    input: $("chat-input"),
    send: $("chat-send"),
    left: $("chat-left"),
    abilities: $("agent-abilities"),
  };
  let open = false;
  let sending = false;
  let messages = [];
  let left = null;
  let epoch = 0; // bumped on reset, so an answer for another wallet or session is dropped
  let ready = null; // the history read, once per session
  let past = 0; // how many of the messages came back from the server: those carry no card
  let fromButton = false; // opened from the floating button, so the focus goes back to it
  let atEnd = true; // the conversation shows its newest message: kept so when its box changes size
  let ours = false; // the next scroll event is one this file made
  const heardEvents = new Set(); // the agent's own lines already shown, as "at_ms|text"
  // The floating button is always there, on every page. Whether the overview's ask row is on screen
  // only decides where the focus goes back when the panel closes.
  if (typeof IntersectionObserver === "function") {
    new IntersectionObserver((entries) => {
      document.body.classList.toggle("ask-in-view", entries.some((entry) => entry.isIntersecting));
    }).observe(els.ask);
  }
  const empty = node("p", "chat-empty", "Ask me anything.");
  const earlier = node("p", "chat-earlier", "Earlier messages. Ask again to use a change from them.");
  const typing = node("div", "msg msg-assistant msg-typing");
  typing.append(node("span", "visually-hidden", "Your agent is writing"), node("span", "dots"));
  typing.lastChild.setAttribute("aria-hidden", "true");
  typing.lastChild.append(node("i"), node("i"), node("i"));

  let previousSize = "normal";
  function setSize(size) {
    if (size === "expanded") previousSize = els.panel.dataset.size || "normal";
    els.panel.dataset.size = size;
    const expanded = size === "expanded";
    els.size.setAttribute("aria-pressed", String(expanded));
    els.size.title = expanded ? "Restore chat size" : "Expand chat";
    els.size.setAttribute("aria-label", els.size.title);
  }

  // On mobile the software keyboard can shrink the visual viewport independently of layout.
  const viewport = window.visualViewport;
  function fitKeyboard() {
    if (!viewport || !open || viewport.scale !== 1) return;
    els.panel.style.setProperty("--chat-visible-height", `${viewport.height}px`);
    const below = Math.max(0, window.innerHeight - viewport.height - viewport.offsetTop);
    els.panel.style.setProperty("--chat-keyboard", `${below}px`);
  }
  viewport?.addEventListener("resize", fitKeyboard);
  viewport?.addEventListener("scroll", fitKeyboard);

  function applyLabel() {
    if (host.demo()) return "Apply in this example";
    return host.running() ? "Sign to apply" : "Sign and start";
  }

  function paintCard(message) {
    const { proposal, state } = message;
    const rows = proposalRows(proposal, host.spec, host.presetName);
    const parts = [node("h3", "proposal-title", "Proposed change")];
    if (rows) {
      const list = node("dl", "proposal-rows");
      rows.forEach((row) => {
        const value = node("dd");
        const arrow = node("span", "proposal-arrow", "→");
        arrow.setAttribute("aria-hidden", "true");
        value.append(node("span", "proposal-was", row.from), node("span", "visually-hidden", " becomes "), arrow, node("span", "proposal-now", row.to));
        list.append(node("dt", null, row.label), value);
      });
      parts.push(list);
    }
    if (proposal.summary) {
      if (rows) {
        const full = node("details", "proposal-full");
        full.append(node("summary", null, host.demo() ? "All settings after the change" : "What your wallet will show"), node("p", null, proposal.summary));
        parts.push(full);
      } else {
        parts.push(node("p", "proposal-line", proposal.summary));
      }
    }
    if (state === "applied") {
      parts.push(node("p", "proposal-done", host.demo() ? "Applied to the example. Nothing was signed." : "Applied. The agent now runs with these settings."));
    } else if (CARD_NOTES[state]) {
      parts.push(node("p", "proposal-note", CARD_NOTES[state]));
    } else {
      const starts = !host.demo() && !host.running();
      const note = host.demo()
        ? "Example only. Nothing is signed."
        : `Nothing changes until you sign.${starts ? " Signing also starts the agent." : ""}`;
      parts.push(node("p", "proposal-note", note));
      if (message.error) {
        const error = node("p", "error");
        fillWithSupport(error, message.error);
        error.setAttribute("role", "alert");
        parts.push(error);
      }
      const actions = node("div", "proposal-actions");
      const apply = node("button", "primary", state === "signing" ? "Waiting for your wallet" : applyLabel());
      apply.type = "button";
      apply.dataset.act = "apply";
      apply.disabled = state === "signing" || host.busy();
      apply.addEventListener("click", () => applyCard(message));
      const dismiss = node("button", null, "Dismiss");
      dismiss.type = "button";
      dismiss.dataset.act = "dismiss";
      dismiss.disabled = state === "signing" || host.busy();
      dismiss.addEventListener("click", () => setState(message, "dismissed"));
      actions.append(apply, dismiss);
      parts.push(actions);
    }
    message.card.dataset.state = state;
    message.card.replaceChildren(...parts);
  }

  function setState(message, state) {
    message.state = state;
    paintCard(message);
  }

  function build(message) {
    // An "event" is the agent's own line about something it did (HALO_CHAT_ACTS): its words, marked as news.
    const el = node("div", message.role === "event" ? "msg msg-assistant msg-event" : `msg msg-${message.role}`);
    if (message.role !== "notice") el.append(node("span", "visually-hidden", message.role === "user" ? "You: " : "Your agent: "));
    el.append(node("p", "msg-text", message.text));
    if (message.proposal) {
      message.card = node("section", "proposal");
      message.card.setAttribute("aria-label", "Proposed change to your settings");
      el.append(message.card);
      paintCard(message);
    }
    // A withdrawal to the owner's own wallet: the page's own card, signed like the Withdraw button's.
    if (message.withdraw && host.withdrawCard) {
      const card = host.withdrawCard(message.withdraw);
      if (card) el.append(card);
    }
    // A transfer in from another chain: the page's own card, which asks for the cost and hands the wallet the transfer.
    if (message.bring && host.bringCard) {
      const card = host.bringCard(message.bring);
      if (card) {
        el.append(card);
        // It grows as the cost comes in and the transfer goes on: the newest of it stays in view, as a new message would.
        if (typeof ResizeObserver === "function") new ResizeObserver(() => {
          if (atEnd) toEnd();
        }).observe(card);
      }
    }
    message.el = el;
    return message;
  }

  function paint() {
    const rows = messages.map((message) => message.el);
    if (past) rows.splice(past, 0, earlier);
    if (!rows.length && !sending) rows.push(empty);
    if (sending) rows.push(typing);
    els.log.replaceChildren(...rows);
    atEnd = true;
    toEnd();
    els.chips.hidden = messages.some((message) => message.role === "user") || sending; // the agent's own lines leave the starters there
    host.conversation?.(messages.filter((message) => message.role === "user").length); // what the visitor has asked so far
  }

  function add(message) {
    messages.push(build(message));
    paint();
    return message;
  }

  // The newest message stays in view when the conversation's box changes size (the character's
  // settings or bigger face open above it, the window or a phone's keyboard), unless the reader had
  // scrolled up to read something earlier. A scroll made here is not the reader's: while a face grows,
  // the box shrinks again before that scroll is reported, which would read as having scrolled up. The
  // browser reports it before the next frame, so the mark lasts until then.
  function toEnd() {
    const end = els.log.scrollHeight - els.log.clientHeight;
    if (Math.abs(els.log.scrollTop - end) < 1) return;
    ours = true;
    els.log.scrollTop = end;
    requestAnimationFrame(() => {
      ours = false;
    });
  }
  els.log.addEventListener("scroll", () => {
    if (ours) return;
    atEnd = els.log.scrollHeight - els.log.scrollTop - els.log.clientHeight < 24;
  }, { passive: true });
  if (typeof ResizeObserver === "function") {
    new ResizeObserver(() => {
      if (atEnd) toEnd();
    }).observe(els.log);
  }

  function loadHistory() {
    if (ready) return ready;
    const mine = epoch;
    ready = (async () => {
      if (host.demo()) return;
      try {
        const body = await host.history();
        if (mine !== epoch) return;
        const kept = (body.turns || []).map((turn) => {
          const role = turn.role === "user" ? "user" : turn.role === "event" ? "event" : "assistant";
          if (role === "event") heardEvents.add(`${turn.at_ms}|${turn.text}`);
          return build({ role, text: String(turn.text || "") });
        });
        messages = [...kept, ...messages];
        past = kept.length;
        if (typeof body.left_today === "number") left = body.left_today;
        paint();
        sync();
      } catch (error) {
        if (mine !== epoch) return;
        ready = null; // earlier messages are a convenience: read again the next time the panel opens
        host.ended(error);
      }
    })();
    return ready;
  }

  async function submit(raw) {
    const text = String(raw || "").trim().slice(0, MAX_CHARS);
    if (!text || sending || host.busy() || !host.available()) return;
    const mine = epoch;
    sending = true;
    host.asking?.();
    add({ role: "user", text });
    sync();
    try {
      await loadHistory(); // first, so the order on screen is the order the server keeps
      if (mine !== epoch) return;
      const body = await host.send(text);
      if (mine !== epoch) return;
      if (typeof body.left_today === "number") left = body.left_today;
      sending = false;
      if (body.proposal) {
        messages.forEach((message) => {
          if (message.proposal && message.state === "pending") setState(message, "stale");
        });
      }
      const said = add({ role: body.notice ? "notice" : "assistant", text: String(body.reply || ""), proposal: body.proposal || null, bring: body.bring || null, withdraw: body.withdraw || null, state: "pending" });
      host.spoke?.(body, said.el.querySelector(".msg-text")); // the agent's face and voice, when the page has them
    } catch (error) {
      if (mine !== epoch) return;
      sending = false;
      if (host.ended(error)) return;
      add({ role: "notice", text: host.explain(error) });
    } finally {
      if (mine === epoch) {
        sending = false;
        paint();
        sync();
      }
    }
  }

  async function applyCard(message) {
    if (message.state !== "pending" || host.busy()) return;
    if (!stillCurrent(message.proposal, host.current())) {
      setState(message, "outdated");
      return;
    }
    const mine = epoch;
    message.error = null;
    setState(message, "signing");
    try {
      await host.apply(message.proposal);
      if (mine !== epoch) return;
      setState(message, "applied");
    } catch (error) {
      if (mine !== epoch) return;
      if (host.ended(error)) return;
      message.error = host.explain(error, true);
      setState(message, "pending");
    }
  }

  /** Brings every control in line with the page: who may chat, what is busy, what the agent is doing. */
  function sync() {
    const can = host.available();
    if (!can) open = false;
    els.ask.hidden = !can;
    els.launch.hidden = !can || open;
    els.panel.hidden = !can || !open;
    els.launch.setAttribute("aria-expanded", String(open));
    document.body.classList.toggle("has-chat", can);
    if (!can) return;
    const busy = host.busy();
    empty.textContent = host.emptyText?.() || "Ask me anything."; // the character's words, when there is one
    els.sub.textContent = host.demo() ? "Scripted answers." : "";
    els.sub.hidden = !host.demo();
    els.send.disabled = busy || sending || !els.input.value.trim();
    els.askSend.disabled = busy || sending; // with nothing typed it opens the panel
    document.querySelectorAll("[data-ask]").forEach((chip) => {
      chip.disabled = busy || sending;
    });
    if (els.abilities) els.abilities.disabled = busy || sending;
    // The day's allowance is said only when it is nearly used up: a meter is not a conversation.
    els.left.textContent = host.demo() || left === null || left >= LOW_LEFT ? "" : `${left} messages left today`;
    // The first starter follows what the agent is doing: waiting for a trade, or holding one.
    const holding = Boolean(host.holding?.());
    els.chips.querySelectorAll("[data-when]").forEach((chip) => {
      chip.hidden = chip.dataset.when !== (holding ? "holding" : "flat");
    });
    messages.forEach((message) => {
      if (!message.proposal || message.state !== "pending") return;
      message.card.querySelectorAll("button").forEach((button) => {
        button.disabled = busy;
      });
      const apply = message.card.querySelector("[data-act='apply']");
      if (apply) apply.textContent = applyLabel();
    });
  }

  function show(text, viaButton = false) {
    if (!host.available()) return;
    fromButton = viaButton;
    open = true;
    fitKeyboard();
    sync();
    paint();
    loadHistory();
    // A visitor opening the character on a phone can start speaking without a keyboard covering it.
    if (window.matchMedia("(pointer: coarse)").matches) els.log.focus({ preventScroll: true });
    else els.input.focus();
    host.opened?.(Boolean(text));
    if (text) submit(text);
  }

  function hide() {
    if (!open) return;
    open = false;
    sync();
    host.closed?.();
    // Back to where the chat was opened from: the ask row while it is on screen, else the button.
    if (!fromButton && document.body.classList.contains("ask-in-view") && !els.ask.hidden) els.askInput.focus();
    else if (!els.launch.hidden) els.launch.focus();
  }

  /** Forgets the conversation: another wallet, or the session ended. */
  function reset() {
    epoch += 1;
    open = false;
    setSize("normal");
    sending = false;
    messages = [];
    heardEvents.clear();
    past = 0;
    left = null;
    ready = null;
    els.input.value = "";
    els.askInput.value = "";
    paint();
    sync();
  }

  els.launch.addEventListener("click", () => show("", true));
  els.close.addEventListener("click", hide);
  els.size.addEventListener("click", () => setSize(els.panel.dataset.size === "expanded" ? previousSize : "expanded"));
  els.panel.addEventListener("keydown", (event) => {
    if (event.key !== "Escape") return;
    if (els.panel.dataset.size === "expanded") setSize(previousSize);
    else hide();
  });
  els.form.addEventListener("submit", (event) => {
    event.preventDefault();
    const text = els.input.value;
    if (!text.trim() || sending || host.busy()) return;
    els.input.value = "";
    submit(text);
  });
  els.input.addEventListener("input", sync);
  els.input.addEventListener("keydown", (event) => {
    // Enter sends and Shift+Enter breaks the line. An Enter that picks a word in an input method is neither.
    if (event.key !== "Enter" || event.shiftKey || event.isComposing) return;
    event.preventDefault();
    els.form.requestSubmit();
  });
  els.askForm.addEventListener("submit", (event) => {
    event.preventDefault();
    if (sending || host.busy()) return;
    const text = els.askInput.value.trim();
    els.askInput.value = "";
    show(text);
  });
  document.querySelectorAll("[data-ask]").forEach((chip) => {
    chip.addEventListener("click", () => show(chip.dataset.ask));
  });

  /** The agent's own lines about what it did since the conversation was read (HALO_CHAT_ACTS): read
   *  again and added at the end, each once. Nothing before the first read of the conversation. */
  let pulling = false;
  async function pull() {
    if (!ready || pulling || host.demo()) return;
    const mine = epoch;
    pulling = true;
    try {
      await ready;
      const body = await host.history();
      if (mine !== epoch) return;
      (body.turns || []).forEach((turn) => {
        const key = `${turn.at_ms}|${turn.text}`;
        if (turn.role !== "event" || heardEvents.has(key)) return;
        heardEvents.add(key);
        const said = add({ role: "event", text: String(turn.text || "") });
        if (open) host.spoke?.({ reply: said.text, emotion: "neutral" }, said.el.querySelector(".msg-text"));
      });
    } catch {
      // The next change brings them.
    } finally {
      pulling = false;
    }
  }

  /** A line the agent says on its own (a greeting, the example's tour): shown, never sent or kept.
   *  Resolves to the line's text on screen, or null when it was not shown. */
  async function say(text) {
    const mine = epoch;
    await loadHistory(); // after the earlier messages, as they are on the server
    if (mine !== epoch || !text) return null;
    return add({ role: "assistant", text: String(text) }).el.querySelector(".msg-text");
  }

  // "What can you do?" is answered by the page, the same for every account, so it is never sent and
  // spends none of the day's messages. The face says it like a reply.
  els.abilities?.addEventListener("click", async () => {
    const text = host.abilities?.();
    if (!text || sending || host.busy()) return;
    host.asking?.();
    const el = await say(text);
    if (el) host.spoke?.({ reply: text, emotion: "neutral" }, el);
  });

  paint();
  function revealView() {
    if (!open) return;
    setSize("beside-view");
    // Dismiss a phone keyboard while keeping subsequent voice input and the transcript available.
    if (els.input === document.activeElement) els.size.focus({ preventScroll: true });
  }
  return { sync, reset, say, pull, revealView, open: show, submit: (text) => open ? submit(text) : show(text) };
}
