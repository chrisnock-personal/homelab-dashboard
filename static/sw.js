// Service worker for installing the dashboard on a phone (#27).
// It caches only the offline screen and its icon. It never stores /api/ answers, so no old figure can be shown as live.
// Bump CACHE when this file changes; activate removes every other cache, so a new version replaces the old one.
const CACHE = "homelab-offline-v1";
const OFFLINE = ["./offline.html", "./icons/icon-192.png"];

self.addEventListener("install", (event) => {
  event.waitUntil(caches.open(CACHE).then((cache) => cache.addAll(OFFLINE)));
  self.skipWaiting();
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys()
      .then((names) => Promise.all(names.filter((name) => name !== CACHE).map((name) => caches.delete(name))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (event) => {
  const request = event.request;
  if (request.method !== "GET") return;
  const url = new URL(request.url);
  if (url.origin !== self.location.origin) return;
  // Live data is never served from the cache.
  if (url.pathname.startsWith("/api/")) return;
  // A page that cannot be reached shows the offline screen; the page itself is not kept.
  if (request.mode === "navigate") {
    event.respondWith(fetch(request).catch(() => caches.match("./offline.html", { cacheName: CACHE })));
  }
});
