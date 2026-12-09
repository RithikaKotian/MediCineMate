/* MedicineMate 2.0 Caregiver UI Interactions & Browser Push Subscription */

document.addEventListener("DOMContentLoaded", function () {
  var toggleBtn = document.getElementById("nav-toggle");
  var navLinks = document.getElementById("nav-links");
  if (toggleBtn && navLinks) {
    toggleBtn.addEventListener("click", function () {
      navLinks.classList.toggle("open");
    });
  }

  // Live dashboard polling for device status & pending alert badge
  var dashboardEl = document.getElementById("dashboard-root");
  if (dashboardEl) {
    setInterval(function () {
      fetch("/api/dashboard/live", { credentials: "same-origin" })
        .then(function (resp) {
          return resp.ok ? resp.json() : null;
        })
        .then(function (data) {
          if (!data) return;
          if (data.devices) {
            data.devices.forEach(function (dev) {
              var badge = document.getElementById("device-badge-" + dev.id);
              if (badge) {
                badge.textContent = dev.status_label;
                badge.className = "badge " + (dev.is_connected ? "badge-online" : "badge-warning");
              }
            });
          }
          var alertStat = document.getElementById("stat-pending-alerts");
          if (alertStat && typeof data.pending_alerts === "number") {
            alertStat.textContent = data.pending_alerts;
          }
        })
        .catch(function () {});
    }, 15000);
  }
});

function toggleInlineForm(id) {
  var el = document.getElementById(id);
  if (el) {
    el.style.display = el.style.display === "none" ? "" : "none";
  }
}

function copyTextInput(inputId, feedbackId) {
  var input = document.getElementById(inputId);
  var feedback = document.getElementById(feedbackId);
  if (!input) return;
  input.select();
  input.setSelectionRange(0, 99999);
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(input.value).then(function () {
      if (feedback) feedback.textContent = "Copied!";
    });
  } else {
    document.execCommand("copy");
    if (feedback) feedback.textContent = "Copied!";
  }
}

function urlBase64ToUint8Array(base64String) {
  var padding = "=".repeat((4 - (base64String.length % 4)) % 4);
  var base64 = (base64String + padding).replace(/-/g, "+").replace(/_/g, "/");
  var rawData = window.atob(base64);
  var outputArray = new Uint8Array(rawData.length);
  for (var i = 0; i < rawData.length; ++i) {
    outputArray[i] = rawData.charCodeAt(i);
  }
  return outputArray;
}

async function enableCaregiverPush(vapidPublicKey, csrfToken) {
  var statusEl = document.getElementById("caregiver-push-status");
  try {
    if (!("serviceWorker" in navigator) || !("PushManager" in window)) {
      throw new Error("This browser does not support Web Push notifications.");
    }
    if (!vapidPublicKey) {
      throw new Error("VAPID keys are not configured on the server.");
    }
    if (statusEl) statusEl.textContent = "Enabling browser alerts...";

    var reg = await navigator.serviceWorker.register("/sw.js", { scope: "/" });
    await navigator.serviceWorker.ready;

    var permission = await Notification.requestPermission();
    if (permission !== "granted") {
      throw new Error("Notification permission was not granted.");
    }

    var sub = await reg.pushManager.subscribe({
      userVisibleOnly: true,
      applicationServerKey: urlBase64ToUint8Array(vapidPublicKey)
    });

    var resp = await fetch("/api/caregiver/push/subscribe", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-CSRFToken": csrfToken
      },
      body: JSON.stringify(sub.toJSON())
    });

    if (!resp.ok) {
      throw new Error("Failed to register browser subscription.");
    }

    if (statusEl) {
      statusEl.textContent = "Browser notifications enabled on this device.";
      statusEl.style.color = "#15803d";
    }
    setTimeout(function () { location.reload(); }, 800);
  } catch (err) {
    if (statusEl) {
      statusEl.textContent = err.message || "Could not enable browser alerts.";
      statusEl.style.color = "#b91c1c";
    }
  }
}

async function removeCaregiverSubscription(subId, csrfToken) {
  await fetch("/api/caregiver/push/unsubscribe", {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "X-CSRFToken": csrfToken
    },
    body: JSON.stringify({ id: subId })
  });
  location.reload();
}
