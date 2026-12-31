// Shows alerts from the PC, even when the page is closed.
self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (event) => event.waitUntil(self.clients.claim()));

self.addEventListener("push", (event) => {
  const { title, body, tag, t } = event.data.json();
  event.waitUntil(self.registration.showNotification(title, {
    body, tag, renotify: true, timestamp: t * 1000, icon: "/icon.png", badge: "/badge.png",
  }));
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  event.waitUntil(self.clients.matchAll({ type: "window" }).then((pages) =>
    (pages.length ? pages[0].focus() : self.clients.openWindow("/"))));
});
