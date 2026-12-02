// The language the agent speaks and writes in. The owner's choice in this browser wins; until they
// make one, it is the first of the browser's preferred languages that the agent has, else English.
export const LANGS = ["en", "ko"];

export function startLang(chosen, preferred) {
  if (LANGS.includes(chosen)) return chosen;
  for (const tag of preferred || []) {
    const base = String(tag || "").trim().toLowerCase().split(/[-_]/)[0];
    if (LANGS.includes(base)) return base;
  }
  return "en";
}

// The browser's preferred languages, most preferred first (Accept-Language order).
export function browserLangs(nav = globalThis.navigator) {
  if (!nav) return [];
  if (Array.isArray(nav.languages) && nav.languages.length) return nav.languages;
  return nav.language ? [nav.language] : [];
}
