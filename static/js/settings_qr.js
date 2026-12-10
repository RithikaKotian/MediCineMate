/* Settings page: caregiver "open on phone" QR. Elderly QR is managed on its Device Setup page. */
(function () {
  "use strict";

  // ---------- Caregiver (family member) phone QR ----------
  var card = document.getElementById("mobile-link-card");
  if (card) {
    var img = document.getElementById("mobile-qr-img");
    var placeholder = document.getElementById("mobile-qr-placeholder");
    var timerEl = document.getElementById("mobile-qr-timer");
    var urlEl = document.getElementById("mobile-qr-url");
    var warnEl = document.getElementById("mobile-qr-warn");
    var refreshBtn = document.getElementById("mobile-qr-refresh");
    var countdown = null;

    function fmt(secs) {
      var m = Math.floor(secs / 60), s = secs % 60;
      return m + ":" + (s < 10 ? "0" : "") + s;
    }

    function showExpired() {
      img.style.display = "none";
      placeholder.style.display = "flex";
      placeholder.textContent = "Expired";
      timerEl.textContent = "QR code expired";
      timerEl.className = "badge badge-warning";
      urlEl.textContent = "";
    }

    function startTimer(secs) {
      clearInterval(countdown);
      var left = secs;
      timerEl.className = "badge badge-info";
      timerEl.textContent = "Valid for " + fmt(left);
      countdown = setInterval(function () {
        left -= 1;
        if (left <= 0) {
          clearInterval(countdown);
          showExpired();
        } else {
          timerEl.textContent = "Valid for " + fmt(left);
        }
      }, 1000);
    }

    function loadMobileQr() {
      placeholder.style.display = "flex";
      placeholder.textContent = "Generating…";
      img.style.display = "none";
      refreshBtn.disabled = true;
      fetch(card.dataset.mobileLinkUrl, {
        method: "POST",
        credentials: "same-origin",
        headers: { "X-CSRFToken": card.dataset.csrf, "Content-Type": "application/json" },
        body: "{}"
      })
        .then(function (r) { if (!r.ok) throw new Error("failed"); return r.json(); })
        .then(function (d) {
          img.src = d.qr_data_uri;
          img.style.display = "block";
          placeholder.style.display = "none";
          warnEl.style.display = d.reachable ? "none" : "block";
          urlEl.textContent = d.base_url;
          startTimer(d.expires_in);
        })
        .catch(function () {
          placeholder.textContent = "Error";
          timerEl.className = "badge badge-warning";
          timerEl.textContent = "Could not create QR. Try again.";
        })
        .then(function () { refreshBtn.disabled = false; });
    }

    refreshBtn.addEventListener("click", loadMobileQr);
    loadMobileQr();
  }

})();
