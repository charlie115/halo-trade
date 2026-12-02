import { shape } from "./chart.js";

// The Halo seal: a decision's fingerprint (32 bytes) drawn as a ring of 32 ticks, one for each byte,
// each as long as its byte is large. Every record gets a shape of its own, so the one worked out in
// the browser and the one Injective holds can be matched by eye. The ring is open and grey while the
// record waits to be locked, and closes in the accent once Injective holds it: orange means that and
// nothing else.

const TICKS = 32;
const RING = 23; // the ring's radius, in a 100 × 100 box centred on 0
const ROOT = 25.5; // where the ticks start: on the ring, so it reads as a stamp, not rays
const SHORTEST = 4;
const LONGEST = 20;

/** The fingerprint's 32 bytes, or null when it is not one (64 hex digits, with or without 0x). */
export function sealBytes(hash) {
  const hex = typeof hash === "string" ? hash.trim().replace(/^0x/i, "") : "";
  if (!/^[0-9a-f]{64}$/i.test(hex)) return null;
  return Array.from({ length: TICKS }, (_, index) => parseInt(hex.slice(index * 2, index * 2 + 2), 16));
}

/** The 32 ticks as one path, clockwise from the top. */
export function sealPath(bytes) {
  return bytes
    .map((byte, index) => {
      const angle = (index / TICKS) * 2 * Math.PI - Math.PI / 2;
      const end = ROOT + SHORTEST + (byte / 255) * (LONGEST - SHORTEST);
      const cos = Math.cos(angle);
      const sin = Math.sin(angle);
      return `M${(ROOT * cos).toFixed(2)} ${(ROOT * sin).toFixed(2)}L${(end * cos).toFixed(2)} ${(end * sin).toFixed(2)}`;
    })
    .join("");
}

// Seals drawn open in this page: when one of them comes back locked, it closes in front of the eye.
const seenOpen = new Set();

/**
 * The seal for a fingerprint, or null when there is none to draw. `size` is "sm" (a list row), "md"
 * (a card) or "lg" (the receipt check). It carries no text of its own: the words beside it say it.
 */
export function sealMark(hash, { locked = false, size = "sm", computed = false } = {}) {
  const bytes = sealBytes(hash);
  if (!bytes) return null;
  const key = String(hash).toLowerCase();
  // `computed`: the same fingerprint worked out here, closed but in ink. Orange means held on Injective.
  const closing = !computed && locked && seenOpen.has(key);
  if (!computed && locked) seenOpen.delete(key);
  else if (!computed) seenOpen.add(key);
  const svg = shape("svg", {
    class: `seal seal-${size}${locked ? " is-locked" : " is-open"}${computed ? " is-computed" : ""}${closing ? " is-closing" : ""}`,
    viewBox: "-50 -50 100 100",
    "aria-hidden": "true",
    focusable: "false",
  });
  svg.append(
    shape("path", { class: "seal-ticks", d: sealPath(bytes) }),
    // pathLength 100 lets the open ring leave the same gap at any size.
    shape("circle", { class: "seal-ring", r: RING, pathLength: 100, transform: "rotate(-90)" }),
  );
  return svg;
}
