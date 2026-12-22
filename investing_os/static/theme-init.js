"use strict";
try {
  var saved = window.localStorage.getItem("ios-theme");
  if (saved === "dark" || saved === "light") {
    document.documentElement.dataset.theme = saved;
  }
} catch (_) {
  /* ignore storage access errors */
}
