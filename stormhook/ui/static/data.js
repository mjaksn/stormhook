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
  // Counts requests, so a slow answer to an earlier click never replaces a later one.
  var latest = 0;

  document.addEventListener("click", function (event) {
    var link = event.target instanceof Element ? event.target.closest("a.data-link") : null;
    if (!link) {
      return;
    }
    event.preventDefault();
    status.textContent = "";
    body.textContent = "Loading.";
    dialog.showModal();
    latest += 1;
    var mine = latest;
    fetch(link.href, { credentials: "same-origin" })
      .then(function (response) {
        if (!response.ok) {
          throw new Error("not ok");
        }
        return response.text();
      })
      .then(function (fragment) {
        if (mine === latest) {
          body.innerHTML = fragment;
        }
      })
      .catch(function () {
        if (mine === latest) {
          body.textContent = "Could not load the data.";
        }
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
      var done = false;
      try {
        area.select();
        done = document.execCommand("copy");
      } catch (e) {
        done = false;
      } finally {
        area.remove();
      }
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
    if (texts.length === 0) {
      status.textContent = "Could not copy";
      return;
    }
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
