// The working behind "Make your version" (fork.js), with no DOM, so it is tested on its own.
import { fieldsFor, sanitize } from "./tune.js";

// The rows shown first; the rest wait under "More rules".
export const MAIN_FIELDS = ["direction", "stop_atr", "take_profit_atr"];

/** The editor's rows that make a strategy: every rule, and how often it checks; never a limit. */
export function ruleFields(spec, tuning) {
  return fieldsFor(spec, tuning)
    .filter((field) => field.group !== "limits" || field.id === "interval_s")
    .map((field) => (field.id === "interval_s" ? { ...field, group: "timing" } : field));
}

/** What the version being made changes from the one it came from, as the server words a change:
 * a label, both values in words, and both as the editor's own values (for a chip). */
export function forkChanges(spec, base, tuning) {
  const before = new Map(ruleFields(spec, base).map((field) => [field.id, field]));
  const worded = (field) => (field.options.find((option) => option.value === field.value) || { label: field.value }).label;
  return ruleFields(spec, tuning)
    .filter((field) => before.has(field.id) && before.get(field.id).value !== field.value)
    .map((field) => {
      const was = before.get(field.id);
      return { field: field.id, label: field.label, from: worded(was), to: worded(field), from_value: was.value, to_value: field.value };
    });
}

/** Another preset as designed, keeping what carries over: direction, how often it checks and the
 * limits (the server's `tuning.switched` does the same). */
export function switchedTuning(spec, from) {
  const out = JSON.parse(JSON.stringify(spec.defaults));
  if (from) {
    out.direction = from.direction;
    out.interval_s = from.interval_s;
    out.risk = { ...from.risk };
  }
  return sanitize(spec, out);
}

/** The conversation the page sends back to the studio: the last `max` turns, each cut to `chars`. */
export function keepHistory(history, max = 8, chars = 1000) {
  return (history || []).slice(-max).map(({ role, content }) => ({ role, content: String(content).slice(0, chars) }));
}

// Why the studio did not answer, in words that point at what still works.
export const STUDIO_ERRORS = {
  STUDIO_DAILY_LIMIT: "That was today's last message to the AI. The menus below still work.",
  STUDIO_BUSY: "The AI has had all its messages for today. The menus below still work.",
  STUDIO_UNAVAILABLE: "The AI is not available right now. The menus below still work.",
  SESSION_REQUIRED: "Your sign-in has ended. Send it again to sign in.",
  RATE_LIMITED: "Too many messages in a minute. Wait a moment.",
  NETWORK: "The server could not be reached.",
};
