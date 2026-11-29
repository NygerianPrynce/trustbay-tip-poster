// Keeps a copy of the upload page on the phone so the home-screen icon always opens,
// even when the connection is slow at launch. Always tries the network first.
const CACHE = 'tip-page-v1';
const SHELL = ['./', 'index.html', 'logo.png', 'icon-180.png', 'icon-192.png', 'icon-512.png', 'manifest.webmanifest'];

self.addEventListener('install', e => {
  e.waitUntil(caches.open(CACHE).then(c => c.addAll(SHELL)).then(() => self.skipWaiting()));
});

self.addEventListener('activate', e => {
  e.waitUntil(caches.keys()
    .then(keys => Promise.all(keys.filter(k => k !== CACHE).map(k => caches.delete(k))))
    .then(() => self.clients.claim()));
});

self.addEventListener('fetch', e => {
  const url = new URL(e.request.url);
  // Only the page itself. Never touch uploads, GitHub API calls, videos or results.
  if (e.request.method !== 'GET' || url.origin !== location.origin) return;
  const path = url.pathname.replace(/^.*?\/trustbay-tip-poster\//, '');
  if (!['', 'index.html', 'logo.png', 'icon-180.png', 'icon-192.png', 'icon-512.png', 'manifest.webmanifest'].includes(path)) return;

  e.respondWith((async () => {
    const cache = await caches.open(CACHE);
    try {
      const net = await Promise.race([
        fetch(e.request),
        new Promise((_, rej) => setTimeout(() => rej(new Error('slow')), 6000)),
      ]);
      if (net.ok) cache.put(e.request, net.clone());
      return net;
    } catch {
      return (await cache.match(e.request, { ignoreSearch: true }))
        || (await cache.match('./'))
        || Response.error();
    }
  })());
});
