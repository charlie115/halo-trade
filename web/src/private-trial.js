// Only the browser tab that prepared the trial can resolve this reference. Public strategy IDs
// still use the server's registry. Keep the wallet's risk limits out of this draft.
import { readDraft, encodeDraft } from "./fork-model.js";

const key = (id) => `halo-private-trial:${id}`;

export function keepTrial(eth, source, token, chips) {
  const id = crypto.randomUUID();
  sessionStorage.setItem(key(id), JSON.stringify({ eth, source: source.id || null, name: source.name || "", token, chips }));
  return `/?trial=${id}`;
}

export function readTrial(id, presets) {
  try {
    const saved = JSON.parse(sessionStorage.getItem(key(id)));
    if (!saved || !/^0x[0-9a-f]{40}$/i.test(saved.eth)) return null;
    const draft = readDraft(saved.token, presets);
    const preset = draft && presets.find((p) => p.id === draft.preset);
    if (!preset || encodeDraft(draft.preset, preset.tuning, draft.tuning) !== saved.token) return null;
    const path = saved.source && /^[a-f0-9]{16}$/.test(saved.source) ? `/strategies/${saved.source}` : "/strategies";
    return { id, privateOwner: saved.eth, preset: preset.id, rules: draft.tuning, name: saved.name || preset.name,
      path: `${path}#draft=${saved.token}`, changes: saved.chips.map((chip) => ({ chip })) };
  } catch {
    return null;
  }
}

export function forgetTrial(id) {
  try { sessionStorage.removeItem(key(id)); } catch { /* already unavailable */ }
}
