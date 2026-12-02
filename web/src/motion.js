// Live figures that move: the digits that changed roll into place (240 ms), and a price flashes the
// colour of its move (600 ms) and settles back to ink. The text is the same text either way, so a
// screen reader, a copy or a test reads exactly what was set. Nothing moves under "reduce motion",
// or the first time a figure is set.

const reduced = () => typeof matchMedia === "function" && matchMedia("(prefers-reduced-motion: reduce)").matches;

// The number a figure shows, for which way it moved: digits, one point, a leading sign.
function valueOf(text) {
  const match = /([−-])?\s*([\d,]+(?:\.\d+)?)/.exec(String(text));
  if (!match) return null;
  const value = Number(match[2].replace(/,/g, ""));
  return match[1] ? -value : value;
}

/** Sets `text` on `element`, rolling the changed digits and, with `flash`, tinting it by the move. */
export function rollText(element, text, { flash = false } = {}) {
  const before = element.textContent;
  if (before === text) return;
  const from = valueOf(before);
  const to = valueOf(text);
  const way = from === null || to === null || from === to ? 0 : to > from ? 1 : -1;
  if (!before || reduced() || before.length !== text.length || way === 0) {
    element.replaceChildren(text);
  } else {
    // What is unchanged stays plain text; each digit that changed rolls in from the side it came.
    const parts = [];
    let plain = "";
    for (let index = 0; index < text.length; index += 1) {
      const char = text[index];
      if (char !== before[index] && /\d/.test(char)) {
        if (plain) parts.push(plain);
        plain = "";
        const digit = document.createElement("span");
        digit.className = way > 0 ? "roll is-up" : "roll is-down";
        digit.textContent = char;
        parts.push(digit);
      } else {
        plain += char;
      }
    }
    if (plain) parts.push(plain);
    element.replaceChildren(...parts);
  }
  if (!flash || way === 0 || reduced()) return;
  element.classList.remove("flash-up", "flash-down");
  void element.offsetWidth; // restart the flash when moves come close together
  element.classList.add(way > 0 ? "flash-up" : "flash-down");
}
