// Where an owner tells us something is wrong. A few messages (a server answer this page refused)
// end by asking for that; this turns their last words into a real link instead of a dead "contact us".
export const SUPPORT_URL = "https://discord.gg/clawarena";
export const TELL_US = "Tell us on Discord.";

/** Puts `text` into `element`; a message ending in TELL_US gets those words as a link to SUPPORT_URL. */
export function fillWithSupport(element, text) {
  if (typeof text !== "string" || !text.endsWith(TELL_US)) {
    element.textContent = text || "";
    return;
  }
  const link = document.createElement("a");
  link.href = SUPPORT_URL;
  link.target = "_blank";
  link.rel = "noopener noreferrer";
  link.textContent = TELL_US.slice(0, -1);
  element.replaceChildren(text.slice(0, -TELL_US.length), link, ".");
}
