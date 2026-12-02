// The header button that switches between the light and dark themes and remembers the choice.

const PAGE = { light: "#f6f5f2", dark: "#0c0c0b" };

// Dark is the page as written; light comes from the device or from the visitor's pick (theme.js).
function current() {
  return document.documentElement.dataset.theme === "light" ? "light" : "dark";
}

function show(button, theme) {
  if (theme === "light") document.documentElement.dataset.theme = "light";
  else delete document.documentElement.dataset.theme;
  button.setAttribute("aria-label", theme === "dark" ? "Switch to light theme" : "Switch to dark theme");
  const colour = document.querySelector('meta[name="theme-color"]');
  if (colour) colour.setAttribute("content", PAGE[theme]);
}

export function bindThemeToggle() {
  const button = document.getElementById("theme-toggle");
  if (!button) return;
  show(button, current());
  // Until the visitor picks one, a change of the device's setting changes the page too.
  const device = typeof window.matchMedia === "function" ? window.matchMedia("(prefers-color-scheme: light)") : null;
  if (device) {
    device.addEventListener("change", (event) => {
      let chosen = null;
      try {
        chosen = localStorage.getItem("halo-theme");
      } catch {
        // Storage is blocked: nothing was picked.
      }
      if (!chosen) show(button, event.matches ? "light" : "dark");
    });
  }
  button.addEventListener("click", () => {
    const next = current() === "dark" ? "light" : "dark";
    show(button, next);
    try {
      localStorage.setItem("halo-theme", next);
    } catch {
      // Storage is blocked: the choice lasts for this page only.
    }
  });
}
