// Copies the text of the element that a button names in its data-copy attribute, and says so
// beside the button. It listens on the page, so a button that arrives later works too.
(function () {
  "use strict";

  function select(source) {
    if (source.value !== undefined) {
      source.focus();
      source.setSelectionRange(0, source.value.length);
    } else {
      window.getSelection().selectAllChildren(source);
    }
  }

  document.addEventListener("click", function (event) {
    var button = event.target.closest("[data-copy]");
    if (!button) {
      return;
    }
    var source = document.getElementById(button.getAttribute("data-copy"));
    var said = button.parentElement.querySelector("[role=status]");
    var copied = false;
    select(source);
    // The newer way to copy is not there on a page opened over plain http, which is how many
    // open Home Assistant.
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
      said.textContent = "Your browser did not let this page copy. It is selected: copy it yourself.";
    };
    if (!navigator.clipboard) {
      byHand();
      return;
    }
    navigator.clipboard.writeText(source.value || source.textContent).then(function () {
      said.textContent = "Copied.";
    }, byHand);
  });
})();
