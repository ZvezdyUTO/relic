// Resolve the paper color before styles load, including on a cold start.
(() => {
  const system = matchMedia("(prefers-color-scheme: dark)");
  const key = "relic.theme";
  let preference;
  try { preference = localStorage.getItem(key); } catch { /* Storage may be disabled. */ }

  function paint() {
    const dark = preference ? preference === "dark" : system.matches;
    document.documentElement.classList.toggle("night", dark);
    const toggle = document.getElementById("themeToggle");
    if (!toggle) return;
    toggle.title = dark ? "切换到浅色模式" : "切换到深色模式";
    toggle.setAttribute("aria-label", toggle.title);
    toggle.querySelector("use").setAttribute("href", dark ? "#sun" : "#moon");
  }

  paint();
  system.addEventListener("change", paint);
  window.addEventListener("storage", event => {
    if (event.key !== key) return;
    preference = event.newValue;
    paint();
  });
  document.addEventListener("DOMContentLoaded", () => {
    paint();
    document.getElementById("themeToggle").addEventListener("click", () => {
      preference = document.documentElement.classList.contains("night") ? "light" : "dark";
      try { localStorage.setItem(key, preference); } catch { /* Session-only theme. */ }
      paint();
    });
  });
})();
