// Canvas plumbing shared by the replay and the comparison: a sharp canvas at any pixel ratio, and
// the theme's colours read from the page's tokens each time, so a theme switch redraws correctly.

export function fit(canvas) {
  const ratio = window.devicePixelRatio || 1;
  const width = canvas.clientWidth;
  const height = canvas.clientHeight;
  if (canvas.width !== Math.round(width * ratio) || canvas.height !== Math.round(height * ratio)) {
    canvas.width = Math.round(width * ratio);
    canvas.height = Math.round(height * ratio);
  }
  const ctx = canvas.getContext("2d");
  ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
  ctx.clearRect(0, 0, width, height);
  return [ctx, width, height];
}

export function colours() {
  const css = getComputedStyle(document.documentElement);
  const read = (name) => css.getPropertyValue(name).trim();
  return {
    ink: read("--ink"),
    ink2: read("--ink-2"),
    ink3: read("--ink-3"),
    line: read("--line"),
    lineStrong: read("--line-strong"),
    paper: read("--paper"),
    halo: read("--halo"),
    note: read("--note"),
    gain: read("--gain"),
    loss: read("--loss"),
    up: read("--candle-up"),
    down: read("--candle-down"),
  };
}

// The same colour with an alpha, for a canvas fill. Accepts #rgb and #rrggbb.
export function alpha(hex, a) {
  let value = hex.replace("#", "");
  if (value.length === 3) value = [...value].map((c) => c + c).join("");
  const n = parseInt(value, 16);
  return `rgba(${(n >> 16) & 255}, ${(n >> 8) & 255}, ${n & 255}, ${a})`;
}

export const MONO = "11px 'JetBrains Mono', ui-monospace, monospace";
