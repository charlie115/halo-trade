// Runs in <head> before the stylesheet paints, so a visitor never sees a flash of the other theme.
// A classic script on purpose: a module would run after paint. A theme picked with the header button
// is kept; until then the page follows the device's own light or dark setting.
let chosen = null;
try {
  chosen = localStorage.getItem("halo-theme");
} catch {
  // Storage is blocked: follow the device.
}
const prefersLight = typeof window.matchMedia === "function" && window.matchMedia("(prefers-color-scheme: light)").matches;
if (chosen === "light" || (chosen !== "dark" && prefersLight)) document.documentElement.dataset.theme = "light";
