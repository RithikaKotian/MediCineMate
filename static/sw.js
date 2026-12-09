/* MedicineMate 2.0 Service Worker for Elderly & Caregiver Web Push Notifications */

self.addEventListener("install", function () {
  self.skipWaiting();
});

self.addEventListener("activate", function (event) {
  event.waitUntil(self.clients.claim());
});

self.addEventListener("push", function (event) {
  var data = {
    title: "MedicineMate",
    body: "You have a new medicine reminder.",
    url: "/",
    tag: "medicinemate-alert",
    requireInteraction: true,
    vibrate: [400, 150, 400, 150, 400]
  };

  if (event.data) {
    try {
      var parsed = event.data.json();
      data = Object.assign(data, parsed);
    } catch (e) {
      data.body = event.data.text();
    }
  }

  var options = {
    body: data.body,
    icon: "/static/icons/icon-192.png",
    badge: "/static/icons/icon-192.png",
    tag: data.tag || "medicinemate-alert",
    renotify: true,
    requireInteraction: data.requireInteraction !== false,
    vibrate: data.vibrate || [400, 150, 400, 150, 400],
    data: { url: data.url || "/" }
  };

  event.waitUntil(self.registration.showNotification(data.title, options));
});

self.addEventListener("notificationclick", function (event) {
  event.notification.close();
  var targetUrl = (event.notification.data && event.notification.data.url) || "/";

  event.waitUntil(
    self.clients.matchAll({ type: "window", includeUncontrolled: true }).then(function (clientList) {
      for (var i = 0; i < clientList.length; i++) {
        var client = clientList[i];
        if (client.url.indexOf(targetUrl) !== -1 && "focus" in client) {
          return client.focus();
        }
      }
      if (self.clients.openWindow) {
        return self.clients.openWindow(targetUrl);
      }
    })
  );
});
