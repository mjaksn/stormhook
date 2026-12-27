// Waits for stormhook to start again after a save, then goes back to the page.
(function () {
  "use strict";
  var note = document.getElementById("restart");
  if (!note) { return; }
  var before = note.dataset.boot;
  var next = note.dataset.next;
  var started = Date.now();
  function check() {
    fetch(note.dataset.bootUrl, { cache: "no-store" })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (body) {
        if (body && body.boot && body.boot !== before) {
          window.location.replace(next);
        } else { later(); }
      })
      .catch(later);
  }
  function later() {
    if (Date.now() - started > 30000) {
      note.textContent = "stormhook has not come back after 30 seconds. Its log says why.";
      return;
    }
    window.setTimeout(check, 700);
  }
  window.setTimeout(check, 500);
})();
