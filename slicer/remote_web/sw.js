// UniSlicer Go: lets the page install as an app, open without a connection to the site, and show the
// printers' notifications while it is closed. Live data always comes from Firebase; only the page's own files
// are cached (network first).
const CACHE = "unislicer-go-v2";
const SHELL = ["./", "index.html", "config.js", "manifest.webmanifest", "icon-192.png", "icon-512.png"];
self.addEventListener("install", e => {
  e.waitUntil(caches.open(CACHE).then(c => c.addAll(SHELL)).then(() => self.skipWaiting()));
});
self.addEventListener("activate", e => {
  e.waitUntil(caches.keys().then(keys => Promise.all(keys.filter(k => k !== CACHE).map(k => caches.delete(k))))
    .then(() => self.clients.claim()));
});
self.addEventListener("fetch", e => {
  const url = new URL(e.request.url);
  if (e.request.method !== "GET" || url.origin !== location.origin) return;   // Firebase and Google: untouched
  if (url.pathname.startsWith("/.netlify/")) return;
  e.respondWith(fetch(e.request).then(r => {
    const copy = r.clone();
    caches.open(CACHE).then(c => c.put(e.request, copy));
    return r;
  }).catch(() => caches.match(e.request).then(r => r || caches.match("index.html"))));
});

// a push from the site's notify function (Firebase Cloud Messaging, data message)
self.addEventListener("push", e => {
  let j = {};
  try { j = e.data ? e.data.json() : {}; } catch (err) { j = { data: { title: "UniSlicer Go", body: e.data ? e.data.text() : "" } }; }
  const n = j.data || j.notification || {};
  const silent = n.silent === "1" || n.silent === true;
  e.waitUntil(self.registration.showNotification(n.title || "UniSlicer Go", {
    body: n.body || "", icon: "icon-192.png", badge: "icon-192.png", tag: n.tag || undefined,
    renotify: !!n.tag && !silent, silent, vibrate: silent ? undefined : [200, 100, 200],
    data: { url: n.url || "./" }, timestamp: Number(n.at) || Date.now()
  }));
});
self.addEventListener("notificationclick", e => {
  e.notification.close();
  e.waitUntil(self.clients.matchAll({ type: "window", includeUncontrolled: true }).then(list => {
    for (const c of list) if ("focus" in c) return c.focus();
    return self.clients.openWindow((e.notification.data && e.notification.data.url) || "./");
  }));
});
