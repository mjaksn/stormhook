// Shows the ID that goes with a new trigger's name while it is typed. stormhook makes it by
// the same rule when the trigger is saved.
(function () {
  "use strict";
  var name = document.getElementById("trigger-name");
  var line = document.getElementById("trigger-id");
  if (!name || !line) {
    return;
  }

  function show() {
    var typed = name.value.replace(/ +/g, " ").trim();
    var good = /^[A-Za-z0-9 ]+$/.test(typed);
    line.querySelector("code").textContent = good ? typed.toLowerCase().replace(/ /g, "-") : "";
    line.hidden = !good;
  }

  name.addEventListener("input", show);
  // A browser can put back what was typed when the page is come back to.
  window.addEventListener("pageshow", show);
  show();
})();
