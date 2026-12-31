// Only public shell assets are cached. Never cache Telegram launch URLs or private data.
const version = 'chanteh-market-v3';
const relativeShell = [
  '/',
  '/styles.css',
  '/market/market.css',
  '/tools/tools.css',
  '/fonts/Vazirmatn.woff2',
  '/icon.svg',
  '/vendor/chart.umd.js',
  '/app.js',
  '/api.js',
  '/ui.js',
  '/market/index.js',
  '/market/chart.js',
  '/market/converter.js',
  '/tools/index.js',
];

const scopePath = new URL(self.registration.scope).pathname.replace(/\/+$/, '');
const shell = relativeShell.map(p => (p === '/' ? (scopePath || '/') : `${scopePath}${p}`));
const shellSet = new Set([
  ...shell,
  ...relativeShell.map(p => (p === '/' ? '/miniapp/' : `/miniapp/assets${p}`)),
]);

self.addEventListener('install', event =>
  event.waitUntil(
    caches.open(version).then(cache =>
      Promise.allSettled(shell.map(url => cache.add(url))),
    ),
  ),
);

self.addEventListener('activate', event =>
  event.waitUntil(
    caches.keys()
      .then(keys => Promise.all(keys.filter(k => k !== version).map(k => caches.delete(k))))
      .then(() => self.clients.claim()),
  ),
);

self.addEventListener('fetch', event => {
  const url = new URL(event.request.url);
  if (event.request.method !== 'GET' || url.origin !== location.origin) return;
  const isAsset = shellSet.has(url.pathname) || url.pathname.startsWith('/miniapp/assets/');
  if (!isAsset) return;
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
