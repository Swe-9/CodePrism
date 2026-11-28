"use strict";
// Runs synchronously in <head> so the saved theme, text size and developer mode apply before first paint.
(() => {
  let prefs = {};
  try { prefs = JSON.parse(localStorage.getItem("cba.prefs") || "{}") || {}; } catch { prefs = {}; }
  const root = document.documentElement;
  const dark = window.matchMedia("(prefers-color-scheme: dark)").matches;
  root.dataset.theme = prefs.theme === "light" || prefs.theme === "dark" ? prefs.theme : (dark ? "dark" : "light");
  root.dataset.dev = prefs.dev === true ? "on" : "off";
  const scale = Number(prefs.fontScale);
  if (scale >= 85 && scale <= 130) root.style.fontSize = `${scale}%`;
})();
