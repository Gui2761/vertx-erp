'use strict';

const CACHE_STATIC = 'vertyx-static-v12';
const CACHE_DYNAMIC = 'vertyx-dynamic-v12';

const STATIC_ASSETS = [
  '/static/pwa/offline.html',
  '/static/pwa/pdv-offline.html',
  '/static/pwa/icon-192.png',
  '/static/pwa/icon-512.png',
  '/static/css/vertyx.css',
  '/static/css/technician.css',
  '/static/css/pdv-offline.css',
  '/static/vendor/bootstrap.min.css',
  '/static/vendor/bootstrap.bundle.min.js',
  '/static/js/vertyx.js',
  '/static/js/vertyx-realtime.js',
  '/static/js/pdv-outbox.js',
  '/static/js/pdv-offline.js'
];

function isBypassPath(pathname) {
  return (
    pathname.startsWith('/realtime/') ||
    pathname.startsWith('/api/') ||
    pathname.startsWith('/notificacoes/') ||
    pathname.startsWith('/painel-operacional/dados/') ||
    pathname.startsWith('/pdv/sincronizacao/')
  );
}

self.addEventListener('install', event => {
  self.skipWaiting();
  event.waitUntil(
    caches.open(CACHE_STATIC).then(cache => {
      return cache.addAll(STATIC_ASSETS).catch(err => {
        console.warn('[SW] Falha ao pré-cachear alguns itens:', err);
      });
    })
  );
});

self.addEventListener('activate', event => {
  event.waitUntil(
    caches.keys().then(keys => {
      return Promise.all(
        keys.filter(key => key !== CACHE_STATIC && key !== CACHE_DYNAMIC)
            .map(key => caches.delete(key))
      );
    }).then(() => self.clients.claim())
  );
});

self.addEventListener('fetch', event => {
  const request = event.request;
  const url = new URL(request.url);

  if (request.method !== 'GET' || url.origin !== self.location.origin) return;
  if (isBypassPath(url.pathname) || request.headers.has('X-VERTYX-Live-Sync')) return;

  // 1. Navegações HTML dinâmicas: sempre Network-First com cache: no-store para nunca atrasar OS
  if (request.mode === 'navigate') {
    event.respondWith(
      fetch(new Request(request, { cache: 'no-store' }))
        .then(networkResponse => {
          const cc = (networkResponse && networkResponse.headers.get('Cache-Control')) || '';
          if (networkResponse && networkResponse.status === 200 && !cc.includes('no-store')) {
            const copy = networkResponse.clone();
            caches.open(CACHE_DYNAMIC).then(cache => cache.put(request, copy));
          }
          return networkResponse;
        })
        .catch(async () => {
          if (url.pathname.startsWith('/pdv/')) {
            const pdvOffline = await caches.match('/static/pwa/pdv-offline.html');
            if (pdvOffline) return pdvOffline;
          }
          const offlineFallback = await caches.match('/static/pwa/offline.html');
          if (offlineFallback) return offlineFallback;
          return new Response('Sem conexão com a internet.', { status: 503, headers: { 'Content-Type': 'text/plain; charset=utf-8' } });
        })
    );
    return;
  }

  // 2. Cache-First estritamente restrito a assets /static/ (nunca JSON/HTML/API)
  const isStaticAsset = url.pathname.startsWith('/static/');
  if (!isStaticAsset) {
    return;
  }

  event.respondWith(
    caches.match(request).then(cachedResponse => {
      if (cachedResponse) {
        fetch(request).then(freshResponse => {
          if (freshResponse && freshResponse.status === 200) {
            caches.open(CACHE_DYNAMIC).then(cache => cache.put(request, freshResponse));
          }
        }).catch(() => {});
        return cachedResponse;
      }

      return fetch(request).then(networkResponse => {
        if (networkResponse && networkResponse.status === 200) {
          const copy = networkResponse.clone();
          caches.open(CACHE_DYNAMIC).then(cache => cache.put(request, copy));
        }
        return networkResponse;
      }).catch(() => {
        if (request.destination === 'image') {
          return caches.match('/static/pwa/icon-192.png');
        }
      });
    })
  );
});

self.addEventListener('push', event => {
  let payload = {};
  try {
    payload = event.data ? event.data.json() : {};
  } catch (e) {
    payload = { title: 'Nova Ordem de Serviço', body: event.data ? event.data.text() : '' };
  }
  const title = payload.title || 'VERTYX · Nova atualização';
  const options = {
    body: payload.body || 'Nova Ordem de Serviço ou chamado disponível.',
    icon: '/static/pwa/icon-192.png',
    badge: '/static/pwa/icon-192.png',
    tag: payload.tag || 'vertyx-os-realtime',
    renotify: true,
    vibrate: [220, 100, 220],
    data: { url: payload.url || '/tecnico/', event_id: payload.event_id || null }
  };

  event.waitUntil((async () => {
    await self.registration.showNotification(title, options);
    const allClients = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
    for (const client of allClients) {
      client.postMessage({ type: 'VERTYX_PUSH_EVENT', payload });
    }
  })());
});

self.addEventListener('notificationclick', event => {
  event.notification.close();
  const targetUrl = (event.notification.data && event.notification.data.url) || '/tecnico/';
  event.waitUntil((async () => {
    const allClients = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
    for (const client of allClients) {
      if ('focus' in client) {
        await client.focus();
        client.postMessage({ type: 'VERTYX_SYNC_NOW' });
        if (targetUrl && 'navigate' in client) {
          try { await client.navigate(targetUrl); } catch (e) {}
        }
        return;
      }
    }
    if (self.clients.openWindow) {
      await self.clients.openWindow(targetUrl);
    }
  })());
});

self.addEventListener('message', event => {
  if (event.data?.type === 'SKIP_WAITING') self.skipWaiting();
});
