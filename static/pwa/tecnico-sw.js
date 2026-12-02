'use strict';

const CACHE_STATIC = 'vertyx-tecnico-shell-v7';
const CACHE_DYNAMIC = 'vertyx-tecnico-dynamic-v7';

const STATIC_ASSETS = [
  '/static/pwa/offline.html',
  '/static/pwa/icon-192.png',
  '/static/pwa/icon-512.png',
  '/static/css/technician.css',
  '/static/vendor/bootstrap.min.css',
  '/static/vendor/bootstrap.bundle.min.js',
  '/static/js/vertyx.js',
  '/static/js/vertyx-realtime.js'
];

self.addEventListener('install', event => {
  self.skipWaiting();
  event.waitUntil(
    caches.open(CACHE_STATIC).then(cache => {
      return cache.addAll(STATIC_ASSETS).catch(err => {
        console.warn('[Tecnico SW] Pré-cacheamento parcial:', err);
      });
    })
  );
});

self.addEventListener('activate', event => {
  event.waitUntil(
    caches.keys().then(keys => {
      return Promise.all(
        keys.filter(k => k.startsWith('vertyx-tecnico-') && k !== CACHE_STATIC && k !== CACHE_DYNAMIC)
            .map(k => caches.delete(k))
      );
    }).then(() => self.clients.claim())
  );
});

self.addEventListener('fetch', event => {
  const request = event.request;
  const url = new URL(request.url);

  if (request.method !== 'GET' || url.origin !== self.location.origin) return;
  if (url.pathname.startsWith('/realtime/') || url.pathname.startsWith('/api/') || url.pathname.startsWith('/notificacoes/') || request.headers.has('X-VERTYX-Live-Sync')) {
    return;
  }

  // Navegações no PWA Técnico: Network-First real sem servir cache antigo online
  if (request.mode === 'navigate') {
    event.respondWith(
      fetch(new Request(request, { cache: 'no-store' }))
        .then(response => {
          const cc = (response && response.headers.get('Cache-Control')) || '';
          if (response && response.status === 200 && !cc.includes('no-store')) {
            const clone = response.clone();
            caches.open(CACHE_DYNAMIC).then(cache => cache.put(request, clone));
          }
          return response;
        })
        .catch(async () => {
          return (await caches.match('/static/pwa/offline.html')) ||
            new Response('Sem conexão com a internet.', { status: 503, headers: { 'Content-Type': 'text/plain; charset=utf-8' } });
        })
    );
    return;
  }

  // Somente assets sob /static/ usam Cache-First + SWR
  if (!url.pathname.startsWith('/static/')) {
    return;
  }

  event.respondWith(
    caches.match(request).then(cached => {
      if (cached) {
        fetch(request).then(fresh => {
          if (fresh && fresh.status === 200) {
            caches.open(CACHE_DYNAMIC).then(c => c.put(request, fresh));
          }
        }).catch(() => {});
        return cached;
      }
      return fetch(request).then(response => {
        if (response && response.status === 200) {
          const clone = response.clone();
          caches.open(CACHE_DYNAMIC).then(c => c.put(request, clone));
        }
        return response;
      }).catch(() => caches.match('/static/pwa/icon-192.png'));
    })
  );
});

self.addEventListener('push', event => {
  let payload = {};
  try {
    payload = event.data ? event.data.json() : {};
  } catch (e) {
    payload = { title: 'Nova OS no VERTYX', body: event.data ? event.data.text() : '' };
  }
  const title = payload.title || 'VERTYX Técnico · Nova OS';
  const options = {
    body: payload.body || 'Você recebeu uma nova Ordem de Serviço.',
    icon: '/static/pwa/icon-192.png',
    badge: '/static/pwa/icon-192.png',
    tag: payload.tag || 'vertyx-tecnico-os',
    renotify: true,
    vibrate: [250, 120, 250],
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
