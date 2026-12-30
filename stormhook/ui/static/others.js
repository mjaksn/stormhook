// Shows a trigger's other conditions one at a time on its form: those in use, and one more
// for each press of the button. Without this script every one is there, and one left empty
// is not used.
(function () {
  "use strict";
  var add = document.getElementById("add-other");
  if (!add) {
    return;
  }
  var others = Array.prototype.slice.call(document.querySelectorAll("[data-other]"));

  // The fields that say an other condition is in use: any of them filled in.
  function fields(other) {
    return Array.prototype.slice.call(other.querySelectorAll("[data-used]"));
  }

  function used(other) {
    return fields(other).some(function (field) {
      return field.value !== "";
    });
  }

  function offer() {
    add.hidden = !others.some(function (other) {
      return other.hidden;
    });
  }

  others.forEach(function (other) {
    var remove = other.querySelector("[data-remove]");
    remove.addEventListener("click", function () {
      // Emptied as well as hidden, so that it is not saved.
      fields(other).forEach(function (field) {
        field.value = "";
      });
      // A box left ticked would be on the next one added, which takes this one's place.
      Array.prototype.forEach.call(
        other.querySelectorAll('input[type="checkbox"]'),
        function (box) {
          box.checked = false;
        }
      );
      other.hidden = true;
      offer();
    });
    remove.hidden = false;
    other.hidden = !used(other);
  });
  add.addEventListener("click", function () {
    var next = others.filter(function (other) {
      return other.hidden;
    })[0];
    if (next) {
      next.hidden = false;
      next.querySelector("select, input").focus();
    }
    offer();
  });
  // A browser can put back what was typed when the page is come back to.
  window.addEventListener("pageshow", function () {
    others.forEach(function (other) {
      if (used(other)) {
        other.hidden = false;
      }
    });
    offer();
  });
  offer();
})();
