// Decoded web app: keeps the app itself available offline and shows story alerts.
// News and stories always come live from the server; only the app's own files are cached.
const CACHE = "decoded-shell-v1";

self.addEventListener("install", (e) => {
  e.waitUntil(caches.open(CACHE).then((c) => c.addAll(["./", "./index.html", "./manifest.webmanifest", "./icon-192.png"])));
  self.skipWaiting();
});

self.addEventListener("activate", (e) => {
  e.waitUntil((async () => {
    for (const k of await caches.keys()) if (k !== CACHE) await caches.delete(k);
    await self.clients.claim();
  })());
});

self.addEventListener("fetch", (e) => {
  const req = e.request;
  const url = new URL(req.url);
  if (req.method !== "GET" || url.origin !== location.origin) return;      // the API is never cached
  if (req.mode === "navigate") {                                            // the page: fresh when online
    e.respondWith(fetch(req).then((res) => {
      caches.open(CACHE).then((c) => c.put("./index.html", res.clone()));
      return res;
    }).catch(() => caches.match("./index.html")));
    return;
  }
  e.respondWith(caches.match(req).then((hit) => hit || fetch(req).then((res) => {   // hashed files never change
    if (res.ok) { const copy = res.clone(); caches.open(CACHE).then((c) => c.put(req, copy)); }
    return res;
  })));
});

self.addEventListener("push", (e) => {
  let d = {};
  try { d = e.data.json(); } catch { d = { title: "Decoded", body: e.data ? e.data.text() : "" }; }
  e.waitUntil(self.registration.showNotification(d.title || "Decoded", {
    body: d.body || "", tag: d.tag || "decoded", icon: "icon-192.png", badge: "icon-192.png",
    data: { url: /^#\/s\/[0-9a-f]{12}$/.test(d.url || "") ? d.url : "#/" },
  }));
});

self.addEventListener("notificationclick", (e) => {
  e.notification.close();
  const hash = e.notification.data?.url || "#/";
  e.waitUntil((async () => {
    const wins = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
    for (const w of wins) {
      if (new URL(w.url).origin === location.origin) {
        w.postMessage({ open: hash });
        return w.focus();
      }
    }
    return self.clients.openWindow("./" + hash);
  })());
});
