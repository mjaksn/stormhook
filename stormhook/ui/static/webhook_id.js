// Makes a Webhook ID for a new target, puts it in the target's URL, and offers it to copy
// into the automation. The ID is made here and goes nowhere but the form.
(function () {
  "use strict";
  var LETTERS = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789";
  var PATH = "/api/webhook/";

  var MISSING =
    "Type your Home Assistant's address at the start of the URL, such as http://192.0.2.20:8123";

  // 32 letters and digits, each as likely as the next: whoever knows the ID can run the
  // automation, so it must not be possible to guess.
  function make() {
    var id = "";
    while (id.length < 32) {
      var byte = window.crypto.getRandomValues(new Uint8Array(1))[0];
      if (byte < 248) {
        id += LETTERS.charAt(byte % 62);
      }
    }
    return id;
  }

  // What comes before the path: what is typed already, or where Home Assistant is.
  function address(typed, base) {
    var end = typed.indexOf(PATH);
    if (end > 0) {
      return typed.slice(0, end);
    }
    var found = /^https?:\/\/[^\/?#]+/i.exec(typed);
    if (found) {
      return found[0];
    }
    return /^[\w.\-]+(:\d+)?$/.test(typed) ? "http://" + typed : base;
  }

  function setUp(maker) {
    var url = document.getElementById(maker.getAttribute("data-url"));
    var made = maker.querySelector("[data-made]");
    var shown = maker.querySelector("[data-id]");
    var said = maker.querySelector("[data-said]");

    // Whether the ID still is the one in the URL, and the URL has an address before it.
    function check() {
      var ending = PATH + shown.value;
      var typed = url.value.trim();
      var used = shown.value !== "" && typed.slice(-ending.length) === ending;
      var whole = /^https?:\/\/[^\/?#]+\//i.test(typed);
      made.hidden = !used;
      url.setCustomValidity(used && !whole ? MISSING : "");
      if (whole && said.textContent === MISSING) {
        said.textContent = "";
      }
      return whole;
    }

    maker.querySelector("[data-make]").addEventListener("click", function () {
      shown.value = make();
      url.value = address(url.value.trim(), maker.getAttribute("data-base")) + PATH + shown.value;
      if (check()) {
        said.textContent = "";
      } else {
        said.textContent = MISSING;
        url.focus();
        url.setSelectionRange(0, 0);
      }
    });

    maker.querySelector("[data-copy]").addEventListener("click", function () {
      shown.focus();
      shown.setSelectionRange(0, shown.value.length);
      // The newer way to copy is not there on a page opened over plain http, which is how
      // many open Home Assistant.
      var copied = false;
      try {
        copied = document.execCommand("copy");
      } catch (error) {
        copied = false;
      }
      if (copied) {
        said.textContent = "Copied.";
        return;
      }
      var byHand = function () {
        said.textContent =
          "Your browser did not let this page copy. The ID is selected: copy it yourself.";
      };
      if (!navigator.clipboard) {
        byHand();
        return;
      }
      navigator.clipboard.writeText(shown.value).then(function () {
        said.textContent = "Copied.";
      }, byHand);
    });

    url.addEventListener("input", check);
    maker.hidden = false;
  }

  Array.prototype.forEach.call(document.querySelectorAll(".webhook-id"), setUp);
})();
