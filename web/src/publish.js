// "Put these settings up as a strategy": a name and one line, sent with the wallet's sign-in. The
// page that comes of it is anyone's to read and apply; the wallet's limits are never part of it.
import { ApiError, publishStrategy } from "./api.js";
import { PUBLISH_ERRORS } from "./strategy-model.js";
import { stable } from "./tune.js";

function node(tag, className, text) {
  const made = document.createElement(tag);
  if (className) made.className = className;
  if (text !== undefined) made.textContent = text;
  return made;
}

const rulesOf = (tuning) => {
  const out = { ...(tuning || {}) };
  delete out.risk;
  return out;
};

/** `choice()` gives {preset, tuning, designed, base?, parent?} or null: `base` is what a made-from
 * strategy started as, and `parent` its id. `signedIn()` gives {eth, session} or null. With `signIn`,
 * a page with no sign-in offers one instead of hiding. */
export function createPublish(root, { choice, signedIn, signIn = null, label = "Publish as a strategy", signInErrors = {} }) {
  let open = false;
  let busy = false;
  let signing = false;
  let done = null; // {key, path, already}
  let failed = null; // {key, text}

  const opener = node("button", "inline publish-open", label);
  opener.type = "button";
  const form = node("form", "publish-form");
  form.hidden = true;
  form.noValidate = true;
  const nameId = `${root.id}-name`;
  const lineId = `${root.id}-line`;
  const nameLabel = node("label", "field", "Name");
  nameLabel.htmlFor = nameId;
  const name = node("input");
  name.id = nameId;
  name.maxLength = 40;
  name.autocomplete = "off";
  name.required = true;
  const lineLabel = node("label", "field", "One line about it, if you like");
  lineLabel.htmlFor = lineId;
  const line = node("input");
  line.id = lineId;
  line.maxLength = 140;
  line.autocomplete = "off";
  const note = node("p", "step-note small", "Anyone can read it and apply it to their own agent, with their own limits. Your limits are not shown. No links or wallet addresses in the name or the line.");
  const send = node("button", "primary", "Publish");
  send.type = "submit";
  const cancel = node("button", "", "Cancel");
  cancel.type = "button";
  const actions = node("div", "actions");
  actions.append(send, cancel);
  form.append(nameLabel, name, lineLabel, line, note, actions);
  const status = node("p", "step-note publish-status");
  status.setAttribute("role", "status");
  const enter = node("button", "inline publish-open", "Sign in with your wallet to publish");
  enter.type = "button";
  enter.setAttribute("aria-haspopup", "dialog");
  enter.hidden = true;
  root.append(enter, opener, form, status);

  const keyOf = (picked) => (picked ? stable([picked.preset, rulesOf(picked.tuning)]) : null);

  function paint() {
    const picked = choice();
    const who = signedIn();
    const key = keyOf(picked);
    // Only rules of one's own: the preset as designed belongs to everyone, and unchanged rules are the strategy they came from.
    const differs = (other) => stable(rulesOf(picked.tuning)) !== stable(rulesOf(other));
    const own = Boolean(picked && picked.designed && differs(picked.designed) && (!picked.base || differs(picked.base)));
    root.hidden = !own || (!who && !signIn);
    if (root.hidden) return;
    const finished = done && done.key === key ? done : null;
    enter.hidden = Boolean(who) || Boolean(finished);
    enter.disabled = signing;
    enter.textContent = signing ? "Waiting for your wallet" : "Sign in with your wallet to publish";
    opener.hidden = !who || open || Boolean(finished);
    form.hidden = !who || !open || Boolean(finished);
    send.disabled = busy;
    cancel.disabled = busy;
    send.textContent = busy ? "Publishing" : "Publish";
    if (finished) {
      const link = node("a", "", "Open its page");
      link.href = finished.path;
      status.replaceChildren(finished.already ? "These rules are already published. " : "Published. ", link);
    } else if (failed && failed.key === key) {
      status.textContent = failed.text;
    } else {
      status.textContent = "";
    }
  }

  enter.addEventListener("click", async () => {
    const picked = choice();
    if (!signIn || signing) return;
    signing = true;
    failed = null;
    paint();
    try {
      open = Boolean(await signIn());
    } catch (error) {
      const code = error && error.code ? error.code : "NETWORK";
      failed = { key: keyOf(picked), text: signInErrors[code] || "Signing in did not finish. Try again." };
    } finally {
      signing = false;
      paint();
    }
    if (open) name.focus();
  });
  opener.addEventListener("click", () => {
    open = true;
    paint();
    name.focus();
  });
  cancel.addEventListener("click", () => {
    open = false;
    failed = null;
    paint();
    opener.focus();
  });
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const picked = choice();
    const who = signedIn();
    if (!picked || !who || busy) return;
    const key = keyOf(picked);
    busy = true;
    failed = null;
    paint();
    try {
      const payload = { eth_address: who.eth, session: who.session, preset: picked.preset, tuning: picked.tuning, name: name.value, description: line.value };
      if (picked.parent) payload.parent = picked.parent;
      const result = await publishStrategy(payload);
      done = { key, path: result.path, already: false };
      open = false;
    } catch (error) {
      const code = error instanceof ApiError ? error.code : "NETWORK";
      if (code === "ALREADY_PUBLISHED" && error.extra && typeof error.extra.path === "string" && error.extra.path.startsWith("/strategies/")) {
        done = { key, path: error.extra.path, already: true };
        open = false;
      } else {
        failed = { key, text: PUBLISH_ERRORS[code] || "It could not be published. Try again." };
      }
    } finally {
      busy = false;
      paint();
    }
  });

  paint();
  return { refresh: paint };
}
