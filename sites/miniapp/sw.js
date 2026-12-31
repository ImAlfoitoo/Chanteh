// Only public shell assets are cached. Never cache Telegram launch URLs or private data.
const version = 'chanteh-market-v2';
const shell = ['/', '/styles.css', '/market/market.css', '/tools/tools.css', '/fonts/Vazirmatn.woff2', '/icon.svg',
  '/vendor/chart.umd.js', '/app.js', '/api.js', '/ui.js', '/market/index.js', '/market/chart.js', '/market/converter.js',
  '/tools/index.js'];
self.addEventListener('install', event => event.waitUntil(caches.open(version).then(cache => cache.addAll(shell))));
self.addEventListener('activate', event => event.waitUntil(self.clients.claim()));
self.addEventListener('fetch', event => {
  const url = new URL(event.request.url);
  if (event.request.method !== 'GET' || url.origin !== location.origin || !shell.includes(url.pathname)) return;
  event.respondWith((async () => {
    const cache = await caches.open(version);
    try {
      const response = await fetch(event.request);
      if (response.ok && !url.search) await cache.put(url.pathname, response.clone()).catch(() => {});
      return response;
    } catch {
      return (await cache.match(url.pathname)) || Response.error();
    }
  })());
});
