// Making a strategy, from someone's ("Make your version") or from a preset ("Make a strategy"):
// say what to change and the AI picks it off the menus, or set the menus by hand. Its changes show
// as chips, one line of 30-day result sits against where it started and holding BTC, and Publish
// puts it up (linked to the strategy it came from, if it came from one). The limits are not here:
// they belong to whoever applies a strategy.
import { ApiError, postBacktest, studioSay } from "./api.js";
import { createPublish } from "./publish.js";
import { SIGN_IN_ERRORS, chipOf, signedPercent } from "./strategy-model.js";
import { MAIN_FIELDS, STUDIO_ERRORS, forkChanges, keepHistory, ruleFields, switchedTuning } from "./fork-model.js";
import { applyChoice, sanitize } from "./tune.js";

const RESULT_DAYS = 30;
const RESULT_WAIT_MS = 700; // after the last change, so a few quick changes cost one replay
// Things to say, for someone who does not know what to ask. Each is sent as typed.
const IDEAS = ["Only short", "Get out sooner", "Skip Fed days", "Check once an hour"];

function node(tag, className, text) {
  const made = document.createElement(tag);
  if (className) made.className = className;
  if (text !== undefined) made.textContent = text;
  return made;
}

function select(root, field, base) {
  const row = node("div", "tune-row");
  row.dataset.changed = String(base.has(field.id) && base.get(field.id) !== field.value);
  const menu = document.createElement("select");
  menu.id = `${root.id}-${field.id.replace(".", "-")}`;
  menu.dataset.field = field.id;
  menu.disabled = Boolean(field.fixed);
  for (const choice of field.options) {
    const option = node("option", "", choice.label);
    option.value = choice.value;
    option.disabled = Boolean(choice.disabled);
    menu.append(option);
  }
  menu.value = field.value;
  const label = node("label", "", field.label);
  label.htmlFor = menu.id;
  const name = node("div", "tune-name");
  const dot = node("span", "tune-dot");
  dot.setAttribute("aria-hidden", "true");
  name.append(label, dot);
  row.append(name, menu);
  return row;
}

/**
 * `source` is {kind: "strategy", id, name, preset, tuning} or {kind: "preset", preset}.
 * `presets` is /onboard/config's list, each with its menus (`tuning`).
 */
export function createFork(root, { source, presets, signedIn, signIn, signOut = () => {} }) {
  const specOf = (id) => {
    const found = (presets || []).find((entry) => entry.id === id);
    return found && found.tuning && found.tuning.options && found.tuning.defaults ? found.tuning : null;
  };
  const nameOf = (id) => ((presets || []).find((entry) => entry.id === id) || { name: id }).name;
  const fromStrategy = source.kind === "strategy";
  let preset = source.preset;
  let spec = specOf(preset);
  const base = fromStrategy ? sanitize(spec, source.tuning) : JSON.parse(JSON.stringify(spec.defaults));
  const baseName = fromStrategy ? source.name : `${nameOf(source.preset)} as designed`;
  let tuning = JSON.parse(JSON.stringify(base));
  let history = [];
  let asked = 0; // the newest replay asked for; an older answer is dropped
  let timer = null;
  let baseResult = null;
  let sending = false;

  // Talking to it.
  const studio = node("div", "studio");
  const log = node("ol", "studio-log");
  log.setAttribute("aria-live", "polite");
  const ideas = node("div", "studio-ideas");
  const form = node("form", "studio-form");
  form.noValidate = true;
  const ask = node("input");
  ask.id = `${root.id}-ask`;
  ask.maxLength = 600;
  ask.autocomplete = "off";
  ask.placeholder = "Say what to change, in your own words";
  const askLabel = node("label", "visually-hidden", "What to change");
  askLabel.htmlFor = ask.id;
  const send = node("button", "primary", "Send");
  send.type = "submit";
  form.append(askLabel, ask, send);
  const studioNote = node("p", "step-note small", "The AI only picks from the menus below. It sees no wallet and sets no limits.");
  studio.append(log, ideas, form, studioNote);
  ideas.append(...IDEAS.map((idea) => {
    const button = node("button", "chip studio-idea", idea);
    button.type = "button";
    button.addEventListener("click", () => say(idea));
    return button;
  }));

  // Or setting it by hand.
  const pick = node("div", "segmented fork-presets");
  pick.setAttribute("role", "group");
  pick.setAttribute("aria-label", "Start from");
  pick.hidden = fromStrategy;
  pick.append(...(presets || []).filter((entry) => specOf(entry.id)).map((entry) => {
    const button = node("button", "", entry.name);
    button.type = "button";
    button.dataset.preset = entry.id;
    button.addEventListener("click", () => {
      if (entry.id === preset) return;
      usePreset(entry.id, switchedTuning(specOf(entry.id), tuning));
      changed();
    });
    return button;
  }));
  const main = node("div", "tune-group fork-fields");
  const more = node("details", "fork-more");
  more.append(node("summary", "", "More rules"));
  const rest = node("div", "tune-group fork-fields");
  more.append(rest);
  const chips = node("ul", "chips fork-chips");
  chips.setAttribute("aria-label", "What you changed");
  const none = node("p", "step-note small", fromStrategy ? `Change a rule to make it yours. It stays linked to ${source.name}.` : "Change a rule to make it yours.");
  const result = node("p", "fork-result");
  result.setAttribute("role", "status");
  const reset = node("button", "inline", fromStrategy ? "Back to its rules" : "Back to the preset");
  reset.type = "button";
  const publishBox = node("div", "publish");
  publishBox.id = `${root.id}-publish`;
  root.append(studio, pick, main, more, none, chips, result, reset, publishBox);

  const publish = createPublish(publishBox, {
    choice: () => ({ preset, tuning, designed: spec.defaults, base: preset === source.preset ? base : null, parent: fromStrategy ? source.id : null }),
    signedIn,
    signIn,
    signInErrors: SIGN_IN_ERRORS,
    label: fromStrategy ? "Publish your version" : "Publish it",
  });

  function usePreset(next, nextTuning) {
    preset = next;
    spec = specOf(next);
    tuning = nextTuning;
  }

  const changesNow = () => {
    if (preset === source.preset) return forkChanges(spec, base, tuning);
    // Another preset: what it changed from that preset as designed, after saying which.
    return [{ field: "preset", chip: `${nameOf(preset)} instead of ${nameOf(source.preset)}` }, ...forkChanges(spec, spec.defaults, tuning)];
  };

  const pct = (answer) => signedPercent(answer.summary.net_pct);

  // One line: the version being made, where it started and holding BTC, over the last 30 days.
  async function replayNow() {
    if (!changesNow().length) {
      result.textContent = "";
      return;
    }
    const mine = ++asked;
    result.textContent = `Testing ${RESULT_DAYS} days of past prices…`;
    try {
      const period = { days: RESULT_DAYS, equity: "100.00" };
      if (!baseResult) baseResult = await postBacktest({ ...period, preset: source.preset, tuning: base });
      const answer = await postBacktest({ ...period, preset, tuning });
      if (mine !== asked) return;
      result.replaceChildren(
        `Last ${RESULT_DAYS} days: yours `, node("b", "", pct(answer)),
        `, ${baseName} `, node("b", "", pct(baseResult)),
        ", holding BTC ", node("b", "", signedPercent(answer.summary.hold_btc_pct)), ".",
      );
    } catch (error) {
      if (mine !== asked) return;
      result.textContent = error && error.code === "RATE_LIMITED" ? "Too many tests in a minute. Change it again shortly." : "Past prices cannot be read right now.";
    }
  }

  function draw() {
    pick.querySelectorAll("button").forEach((button) => button.setAttribute("aria-pressed", String(button.dataset.preset === preset)));
    const before = new Map(preset === source.preset ? ruleFields(spec, base).map((field) => [field.id, field.value]) : []);
    const fields = ruleFields(spec, tuning);
    main.replaceChildren(...fields.filter((field) => MAIN_FIELDS.includes(field.id)).map((field) => select(root, field, before)));
    rest.replaceChildren(...fields.filter((field) => !MAIN_FIELDS.includes(field.id)).map((field) => select(root, field, before)));
    const lines = changesNow();
    chips.replaceChildren(...lines.map((change) => node("li", "chip", change.chip || chipOf(change))));
    none.hidden = lines.length > 0;
    reset.hidden = lines.length === 0;
    if (!lines.length) result.textContent = "";
    publish.refresh();
  }

  function changed() {
    draw();
    clearTimeout(timer);
    timer = setTimeout(replayNow, RESULT_WAIT_MS);
  }

  function line(role, text) {
    const item = node("li", `studio-line is-${role}`, text);
    log.append(item);
    item.scrollIntoView({ block: "nearest" });
  }

  async function say(text) {
    const words = String(text || "").trim();
    if (!words || sending) return;
    sending = true;
    send.disabled = true;
    send.textContent = "Sending";
    line("user", words);
    ask.value = "";
    try {
      let who = signedIn();
      if (!who) who = await signIn();
      const answer = await studioSay({ eth_address: who.eth, session: who.session, text: words, preset, tuning, history: keepHistory(history) });
      history = [...history, { role: "user", content: words }, { role: "assistant", content: answer.reply }];
      line("assistant", answer.reply);
      if (answer.changed && specOf(answer.preset)) {
        usePreset(answer.preset, sanitize(specOf(answer.preset), answer.tuning));
        changed();
      }
    } catch (error) {
      const code = error && error.code ? error.code : "NETWORK";
      if (code === "SESSION_REQUIRED") signOut(); // the next message signs in again
      line("notice", (error instanceof ApiError ? STUDIO_ERRORS[code] : SIGN_IN_ERRORS[code] || STUDIO_ERRORS[code]) || "That did not go through. Try again.");
    } finally {
      sending = false;
      send.disabled = false;
      send.textContent = "Send";
      publish.refresh();
    }
  }

  form.addEventListener("submit", (event) => {
    event.preventDefault();
    say(ask.value);
  });
  root.addEventListener("change", (event) => {
    const menu = event.target.closest("select[data-field]");
    if (!menu) return;
    tuning = applyChoice(spec, tuning, menu.dataset.field, menu.value);
    changed();
    const again = document.getElementById(menu.id);
    if (again) again.focus();
  });
  reset.addEventListener("click", () => {
    usePreset(source.preset, JSON.parse(JSON.stringify(base)));
    asked += 1;
    draw();
  });

  draw();
  return { refresh: () => publish.refresh(), focus: () => ask.focus() };
}
