// Makes a Webhook ID for a new target, puts it in the target's URL, and shows it to copy
// into the automation, which copy.js does. The ID is made here and goes nowhere but the form.
// The box with the URL stays out of sight until somebody asks to type one, where the page
// knows Home Assistant's address and so can make the whole URL.
(function () {
  "use strict";
  var LETTERS = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789";
  var PATH = "/api/webhook/";

  var MISSING =
    "Type your Home Assistant's address at the start of the URL, such as http://192.0.2.20:8123";
  var NEEDED = "Make a Webhook ID, or type a URL.";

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
    var part = document.getElementById("part-of-" + url.id);
    var byHand = maker.querySelector("[data-by-hand]");
    var base = maker.getAttribute("data-base");

    function show(whether) {
      part.hidden = !whether;
      byHand.hidden = whether;
    }

    // Whether the ID still is the one in the URL, and the URL has an address before it.
    function check() {
      var ending = PATH + shown.value;
      var typed = url.value.trim();
      var used = shown.value !== "" && typed.slice(-ending.length) === ending;
      var whole = /^https?:\/\/[^\/?#]+\//i.test(typed);
      made.hidden = !used;
      url.setCustomValidity(used && !whole ? MISSING : "");
      if (whole) {
        said.textContent = "";
      }
      return whole;
    }

    maker.querySelector("[data-make]").addEventListener("click", function () {
      shown.value = make();
      url.value = address(url.value.trim(), base) + PATH + shown.value;
      if (check()) {
        said.textContent = "";
      } else {
        said.textContent = MISSING;
        show(true);
        url.focus();
        url.setSelectionRange(0, 0);
      }
    });

    byHand.addEventListener("click", function () {
      show(true);
      url.focus();
    });

    // A browser cannot point at a box that is out of sight, and would refuse the form
    // without a word.
    url.addEventListener("invalid", function () {
      show(true);
      if (url.value === "") {
        said.textContent = NEEDED;
      }
    });

    url.addEventListener("input", check);
    show(base === "" || maker.hasAttribute("data-shown"));
    maker.hidden = false;
  }

  Array.prototype.forEach.call(document.querySelectorAll(".webhook-id"), setUp);
})();
