// A word's definition opens under the word it explains, on a wide screen, instead of in the middle
// of the page over it. On a phone it stays where the browser puts it, a card in the middle.
// Placed through CSSOM (element.style), which the page's CSP allows; no style attribute in markup.
const WIDE = "(min-width: 40rem)";
const GAP = 8;
const EDGE = 16;

export function anchorDefinitions(root = document) {
  let invoker = null;
  // Which word opened it: the last control pressed that names a popover.
  root.addEventListener("click", (event) => {
    const control = event.target instanceof Element ? event.target.closest("[popovertarget]") : null;
    if (control) invoker = control;
  }, true);
  root.querySelectorAll(".def[popover]").forEach((definition) => {
    definition.addEventListener("toggle", (event) => {
      definition.style.cssText = "";
      if (event.newState !== "open" || !window.matchMedia(WIDE).matches) return;
      if (!invoker || invoker.getAttribute("popovertarget") !== definition.id || !invoker.isConnected) return;
      const word = invoker.getBoundingClientRect();
      const card = definition.getBoundingClientRect();
      const roomBelow = window.innerHeight - word.bottom - GAP - EDGE;
      const top = card.height <= roomBelow ? word.bottom + GAP : Math.max(EDGE, word.top - GAP - card.height);
      const left = Math.min(Math.max(EDGE, word.left), window.innerWidth - card.width - EDGE);
      definition.style.margin = "0";
      definition.style.inset = "auto";
      definition.style.top = `${Math.round(top)}px`;
      definition.style.left = `${Math.round(left)}px`;
    });
  });
}
