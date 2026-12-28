// Searches the list of NWS events on an alert trigger's form, and says which are ticked
// while the search hides them. Without this script the whole list is there to scroll.
(function () {
  "use strict";
  var picker = document.getElementById("events-picker");
  if (!picker) {
    return;
  }
  var search = document.getElementById("events-search");
  var chosen = document.getElementById("events-chosen");
  var none = document.getElementById("events-none");
  var groups = Array.prototype.slice.call(picker.querySelectorAll(".choice-group"));
  var boxes = Array.prototype.slice.call(picker.querySelectorAll("input[type=checkbox]"));

  function filter() {
    var words = search.value.toLowerCase().split(/\s+/).filter(Boolean);
    boxes.forEach(function (box) {
      var name = box.value.toLowerCase();
      box.parentElement.hidden = !words.every(function (word) {
        return name.indexOf(word) !== -1;
      });
    });
    groups.forEach(function (group) {
      group.hidden = !group.querySelector("label:not([hidden])");
    });
    none.hidden = groups.some(function (group) {
      return !group.hidden;
    });
  }

  function count() {
    var names = boxes
      .filter(function (box) {
        return box.checked;
      })
      .map(function (box) {
        return box.value;
      });
    chosen.textContent = names.length ? "Ticked: " + names.join(", ") + "." : "None ticked yet.";
  }

  search.addEventListener("input", filter);
  search.addEventListener("keydown", function (event) {
    // Enter in the search box would save the whole form.
    if (event.key === "Enter") {
      event.preventDefault();
    }
  });
  picker.addEventListener("change", count);
  // A browser can put back what was typed and ticked when the page is come back to.
  window.addEventListener("pageshow", function () {
    filter();
    count();
  });
  search.hidden = false;
  chosen.hidden = false;
  filter();
  count();
})();
