// beam service worker — app-shell cache for installability + offline shell.
// API calls (/api/*, /health) are NEVER cached: they must hit the live server
// (auth + session state). Only the static shell is precached.
const CACHE = 'beam-shell-v1';
const SHELL = [
  '/',
  '/static/icon-192.png',
  '/static/icon-512.png',
  '/static/manifest.webmanifest',
];

self.addEventListener('install', (e) => {
  e.waitUntil(caches.open(CACHE).then((c) => c.addAll(SHELL)).then(() => self.skipWaiting()));
});

self.addEventListener('activate', (e) => {
  e.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k)))
    ).then(() => self.clients.claim())
  );
});

self.addEventListener('fetch', (e) => {
  const url = new URL(e.request.url);
  // Never cache API/auth/health — always network.
  if (url.pathname.startsWith('/api/') || url.pathname === '/health') return;
  if (e.request.method !== 'GET') return;
  // App shell: network-first so updates land, fall back to cache offline.
  e.respondWith(
    fetch(e.request)
      .then((resp) => {
        if (resp.ok && (url.pathname === '/' || url.pathname.startsWith('/static/'))) {
          const copy = resp.clone();
          caches.open(CACHE).then((c) => c.put(e.request, copy));
        }
        return resp;
      })
      .catch(() => caches.match(e.request).then((m) => m || caches.match('/')))
  );
});
