// Making a strategy, from someone's ("Make your version") or from a preset ("Make a strategy"):
// say what to change and the AI picks it off the menus, or set the menus by hand. Its changes show
// as chips, one line of 30-day result sits against where it started and holding BTC, and Publish
// puts it up (linked to the strategy it came from, if it came from one). The limits are not here:
// they belong to whoever applies a strategy.
import { ApiError, postBacktest, studioSay, studioTry } from "./api.js";
import { keepTrial } from "./private-trial.js";
import { createPublish } from "./publish.js";
import { SIGN_IN_ERRORS, chipOf, signedPercent } from "./strategy-model.js";
import { STUDIO_ERRORS, encodeDraft, readDraft, forkChanges, keepHistory, ruleFields, switchedTuning } from "./fork-model.js";
import { applyChoice, sanitize } from "./tune.js";

const RESULT_DAYS = 30;
const RESULT_WAIT_MS = 700; // after the last change, so a few quick changes cost one replay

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
export function createFork(root, { source, presets, signedIn, signIn, signOut = () => {}, title = null }) {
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
  const token = location.hash.match(/^#draft=(.+)$/)?.[1];
  const restored = readDraft(token, presets);
  // Trying it on the owner's own agent is private on every network: the same menus Adjust settings
  // offers, signed by the owner like any change of settings. Publishing is the secondary road.
  const returning = new URLSearchParams(location.search).get("intent") === "test";
  const validReturn = restored && encodeDraft(restored.preset, specOf(restored.preset), restored.tuning) === token;
  if (restored && (!returning || validReturn)) usePreset(restored.preset, restored.tuning);
  let history = [];
  let needsWallet = false; // a visitor's messages for today are used up: the next one connects a wallet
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
  studio.append(form, ideas, log);
  ideas.append(...[base.direction === "short" ? "Only long" : "Only short", "Get out sooner"].map((idea) => {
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
  pick.classList.toggle("fork-start", !fromStrategy);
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
  const more = node("details", "fork-more");
  more.append(node("summary", "", "More rules"));
  const rest = node("div", "tune-group fork-fields");
  more.append(rest);
  const chips = node("ul", "chips fork-chips");
  chips.setAttribute("aria-label", "What you changed");
  chips.setAttribute("aria-live", "polite");
  const result = node("p", "fork-result");
  result.setAttribute("role", "status");
  // From a strategy, the way back to its rules; from a preset the picker above is the way back.
  const reset = node("button", "inline", "Back to its rules");
  reset.type = "button";
  const publishBox = node("div", "publish");
  publishBox.id = `${root.id}-publish`;
  const trial = node("div", "trial-actions");
  const test = node("button", "primary", returning ? "Sign and continue" : "Use it on my agent");
  test.type = "button";
  const summary = node("p", "step-note small");
  const trialError = node("p", "error");
  trialError.setAttribute("role", "alert");
  trialError.hidden = true;
  trial.append(summary, test, trialError);
  root.append(...(fromStrategy ? [] : [pick]), studio, chips, more, result, reset, trial, publishBox);
  if (returning) root.prepend(trial);
  test.addEventListener("click", async () => {
    if (test.disabled || sending) return;
    test.disabled = true;
    trialError.hidden = true;
    try {
      const token = encodeDraft(preset, spec, tuning);
      const labels = changesNow().map((change) => change.chip || chipOf(change));
      const who = signedIn() || await signIn(`/strategies/continue/${fromStrategy ? source.id : "new"}/${token}/test`, { resumedTrial: returning });
      if (!who) return;
      const path = keepTrial(who.eth, source, token, labels);
      location.assign(path);
    } catch (error) {
      trialError.textContent = SIGN_IN_ERRORS[error.code] || "Could not continue. Keep this tab open and try again.";
      trialError.hidden = false;
    } finally {
      test.disabled = false;
    }
  });

  const publish = createPublish(publishBox, {
    choice: () => ({ preset, tuning, designed: spec.defaults, base: preset === source.preset ? base : null, parent: fromStrategy ? source.id : null }),
    signedIn,
    signIn: signInWithDraft,
    signInErrors: SIGN_IN_ERRORS,
    label: fromStrategy ? "Publish your version" : "Publish it",
  });

  function signInWithDraft() {
    const token = encodeDraft(preset, spec, tuning);
    return signIn(`/strategies/continue/${fromStrategy ? source.id : "new"}/${token}`);
  }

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
      // The same figure as where it started says so in words: "yours +27.4%, Trend +27.4%" reads as nothing happened.
      if (pct(answer) === pct(baseResult)) {
        result.replaceChildren(
          `Same as ${fromStrategy ? baseName : nameOf(source.preset)} on the last ${RESULT_DAYS} days: `, node("b", "", pct(answer)),
          ". Holding BTC ", node("b", "", signedPercent(answer.summary.hold_btc_pct)), ".",
        );
        return;
      }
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
    rest.replaceChildren(...fields.map((field) => select(root, field, before)));
    const lines = changesNow();
    summary.textContent = returning
      ? `Draft ready · ${lines.map((change) => change.chip || chipOf(change)).join(" · ") || baseName}`
      : "Only you see it. Nothing is published.";
    chips.replaceChildren(...lines.map((change) => node("li", "chip", change.chip || (change.field === "direction" ? `${change.from} → ${change.to}` : chipOf(change)))));
    chips.hidden = !lines.length;
    reset.hidden = !fromStrategy || lines.length === 0;
    if (title && !fromStrategy) title.textContent = `Change ${nameOf(preset)} by talking`;
    if (!lines.length) result.textContent = "";
    publish.refresh();
  }

  function changed() {
    const url = new URL(location.href);
    url.hash = (returning || changesNow().length) ? `draft=${encodeDraft(preset, spec, tuning)}` : "";
    window.history.replaceState(null, "", url);
    asked += 1;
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
    test.disabled = true;
    send.disabled = true;
    send.textContent = "Sending";
    line("user", words);
    ask.value = "";
    try {
      // Without a wallet it is a visitor's message, a few a day: a first change needs no signature.
      let who = signedIn();
      if (!who && needsWallet) {
        who = await signInWithDraft();
        if (!who) return;
      }
      const message = { text: words, preset, tuning, history: keepHistory(history) };
      const answer = who ? await studioSay({ eth_address: who.eth, session: who.session, ...message }) : await studioTry(message);
      history = [...history, { role: "user", content: words }, { role: "assistant", content: answer.reply }];
      line("assistant", answer.reply);
      if (answer.changed && specOf(answer.preset)) {
        usePreset(answer.preset, sanitize(specOf(answer.preset), answer.tuning));
        changed();
      }
    } catch (error) {
      const code = error && error.code ? error.code : "NETWORK";
      if (code === "SESSION_REQUIRED") signOut(); // the next message signs in again
      if (code === "STUDIO_SIGN_IN") needsWallet = true;
      line("notice", (error instanceof ApiError ? STUDIO_ERRORS[code] : SIGN_IN_ERRORS[code] || STUDIO_ERRORS[code]) || "That did not go through. Try again.");
    } finally {
      sending = false;
      test.disabled = returning && !validReturn;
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
    changed();
  });

  if (returning && !validReturn) {
    test.disabled = true;
    trialError.textContent = "This draft could not be restored. Reopen it from your original browser.";
    trialError.hidden = false;
  }
  if (restored && (!returning || validReturn)) changed();
  else draw();
  return { refresh: () => publish.refresh(), focus: () => ask.focus() };
}
