// Opens the dialog that a button names in its data-open attribute, to ask before something is
// deleted. It is part of the page, since a browser may not show its own confirm box inside
// Home Assistant's frame. The buttons are hidden until this runs.
(function () {
  "use strict";
  Array.prototype.forEach.call(document.querySelectorAll("[data-open]"), function (button) {
    var dialog = document.getElementById(button.getAttribute("data-open"));
    if (!dialog || !dialog.showModal) {
      return;
    }
    button.addEventListener("click", function () {
      dialog.showModal();
    });
    dialog.querySelector("[data-close]").addEventListener("click", function () {
      dialog.close();
    });
    button.hidden = false;
  });
})();
