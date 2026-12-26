/* CSP-safe pre-paint theme initializer: prevents light/dark flash on reload. */
(function () {
  try {
    var saved = null;
    try {
      saved = localStorage.getItem("netchat_theme");
    } catch (e) {}
    var theme = saved === "light" || saved === "dark"
      ? saved
      : (window.matchMedia && window.matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark");
    document.documentElement.setAttribute("data-theme", theme);
    document.documentElement.style.colorScheme = theme;
  } catch (e) {}
})();
