/* SmartTourism 弱网外壳
 *
 * 目标：断网/弱网时至少能打开应用外壳，看到已缓存页面；
 * 不缓存 API 与只读分享页，避免把旧数据当新数据。
 */
const CACHE_NAME = 'st-shell-v1';
const SHELL = ['/', '/manifest.json', '/static/icon-192.png', '/static/icon-512.png'];

self.addEventListener('install', function (event) {
  event.waitUntil(
    caches.open(CACHE_NAME)
      .then(function (cache) { return cache.addAll(SHELL); })
      .then(function () { return self.skipWaiting(); })
      .catch(function () { return self.skipWaiting(); })
  );
});

self.addEventListener('activate', function (event) {
  event.waitUntil(
    caches.keys()
      .then(function (keys) {
        return Promise.all(keys.filter(function (k) { return k !== CACHE_NAME; })
          .map(function (k) { return caches.delete(k); }));
      })
      .then(function () { return self.clients.claim(); })
  );
});

self.addEventListener('fetch', function (event) {
  const req = event.request;
  if (req.method !== 'GET') return;
  const url = new URL(req.url);
  if (url.origin !== location.origin) return;
  // 接口与分享页永远走网络：宁可报错，也不拿缓存冒充实时
  if (url.pathname.startsWith('/api/') || url.pathname.startsWith('/s/')) return;

  if (req.mode === 'navigate') {
    event.respondWith(
      fetch(req).then(function (resp) {
        const copy = resp.clone();
        caches.open(CACHE_NAME).then(function (c) { c.put('/', copy).catch(function () {}); });
        return resp;
      }).catch(function () {
        return caches.match('/').then(function (hit) {
          return hit || new Response(
            '<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width">' +
            '<body style="background:#0b0f0e;color:#eee;font-family:sans-serif;padding:40px;line-height:1.8">' +
            '<h2>当前网络不可用</h2><p>应用外壳尚未缓存，请恢复网络后刷新。</p></body>',
            { headers: { 'Content-Type': 'text/html; charset=utf-8' } }
          );
        });
      })
    );
    return;
  }

  // 静态资源：缓存优先，后台更新
  if (url.pathname.startsWith('/static/')) {
    event.respondWith(
      caches.match(req).then(function (hit) {
        const network = fetch(req).then(function (resp) {
          const copy = resp.clone();
          caches.open(CACHE_NAME).then(function (c) { c.put(req, copy).catch(function () {}); });
          return resp;
        }).catch(function () { return hit; });
        return hit || network;
      })
    );
  }
});
