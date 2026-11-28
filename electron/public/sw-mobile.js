/* 手机版 Service Worker —— 只控制 /mobile.html 这一个页面（scope 写死），
   不碰桌面端同源的其它页面。
   策略（2026-11-29 修）：
   - **HTML / 导航请求：network-first**（原来把 /mobile.html 也 cache-first，
     结果是发版后手机一直加载旧入口 → 旧 hash 的 JS，页面停留在旧版本，
     表现为「改了但手机上没变」；HTML 必须走网络，离线才回落缓存）
   - 静态资源（带 hash 的 js/css）：cache-first（文件名带内容指纹，不会张冠李戴）
   - /api/ 请求：network-first，失败回落最近一次缓存
   - 版本号变了就清旧缓存 */

const CACHE = 'qm-mobile-v2';
const SHELL = ['/mobile.html', '/manifest.webmanifest'];

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches.open(CACHE).then((c) => c.addAll(SHELL)).catch(() => undefined).then(() => self.skipWaiting()),
  );
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches
      .keys()
      .then((keys) => Promise.all(keys.filter((k) => k.startsWith('qm-mobile') && k !== CACHE).map((k) => caches.delete(k))))
      .then(() => self.clients.claim()),
  );
});

function isHtmlRequest(req, url) {
  return req.mode === 'navigate' || url.pathname.endsWith('.html') || url.pathname === '/';
}

self.addEventListener('fetch', (event) => {
  const req = event.request;
  if (req.method !== 'GET') return;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;

  // HTML / 导航：network-first（发版即时生效），离线回落缓存
  if (isHtmlRequest(req, url)) {
    event.respondWith(
      fetch(req)
        .then((resp) => {
          if (resp && resp.ok) {
            const copy = resp.clone();
            caches.open(CACHE).then((c) => c.put(req, copy)).catch(() => undefined);
          }
          return resp;
        })
        .catch(() => caches.match(req).then((hit) => hit || caches.match('/mobile.html'))),
    );
    return;
  }

  if (url.pathname.startsWith('/api/')) {
    event.respondWith(
      fetch(req)
        .then((resp) => {
          if (resp && resp.ok) {
            const copy = resp.clone();
            caches.open(CACHE).then((c) => c.put(req, copy)).catch(() => undefined);
          }
          return resp;
        })
        .catch(() => caches.match(req).then((hit) => hit || Response.error())),
    );
    return;
  }

  event.respondWith(
    caches.match(req).then(
      (hit) =>
        hit ||
        fetch(req).then((resp) => {
          if (resp && resp.ok) {
            const copy = resp.clone();
            caches.open(CACHE).then((c) => c.put(req, copy)).catch(() => undefined);
          }
          return resp;
        }),
    ),
  );
});
