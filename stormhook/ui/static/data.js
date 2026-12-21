// Opens a source's most recent data in the status page's dialog. The sources table
// is replaced every 30 seconds, so clicks are caught on the document.
(function () {
  "use strict";
  var dialog = document.getElementById("data-dialog");
  if (!dialog || typeof dialog.showModal !== "function") {
    return;
  }
  var body = document.getElementById("data-body");
  var status = document.getElementById("data-status");

  document.addEventListener("click", function (event) {
    var link = event.target instanceof Element ? event.target.closest("a.data-link") : null;
    if (!link) {
      return;
    }
    event.preventDefault();
    status.textContent = "";
    body.textContent = "Loading.";
    dialog.showModal();
    fetch(link.href, { credentials: "same-origin" })
      .then(function (response) {
        if (!response.ok) {
          throw new Error("not ok");
        }
        return response.text();
      })
      .then(function (fragment) {
        body.innerHTML = fragment;
      })
      .catch(function () {
        body.textContent = "Could not load the data.";
      });
  });

  document.getElementById("data-close").addEventListener("click", function () {
    dialog.close();
  });

  function copyText(text) {
    if (navigator.clipboard && window.isSecureContext) {
      return navigator.clipboard.writeText(text);
    }
    return new Promise(function (resolve, reject) {
      var area = document.createElement("textarea");
      area.value = text;
      area.setAttribute("readonly", "");
      area.style.position = "fixed";
      area.style.opacity = "0";
      dialog.appendChild(area);
      area.select();
      var done = false;
      try {
        done = document.execCommand("copy");
      } catch (e) {
        done = false;
      }
      area.remove();
      if (done) {
        resolve();
      } else {
        reject(new Error("copy failed"));
      }
    });
  }

  document.getElementById("data-copy").addEventListener("click", function () {
    var texts = Array.prototype.map.call(body.querySelectorAll("pre"), function (pre) {
      return pre.textContent;
    });
    copyText(texts.join("\n\n")).then(
      function () {
        status.textContent = "Copied";
      },
      function () {
        status.textContent = "Could not copy";
      }
    );
  });
})();
