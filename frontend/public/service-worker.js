// Service Worker for Mastermaq PWA - Auto-update on deploy
const CACHE_VERSION = 'v2';
const CACHE_NAME = `mastermaq-cache-${CACHE_VERSION}`;

// Install: skip waiting immediately to activate
self.addEventListener('install', (event) => {
  console.log('[SW] Installing new version...');
  self.skipWaiting();
});

// Activate: claim all clients and clean old caches
self.addEventListener('activate', (event) => {
  console.log('[SW] Activating...');
  event.waitUntil(
    caches.keys().then((cacheNames) => {
      return Promise.all(
        cacheNames
          .filter((name) => name !== CACHE_NAME)
          .map((name) => {
            console.log('[SW] Deleting old cache:', name);
            return caches.delete(name);
          })
      );
    }).then(() => {
      console.log('[SW] Claiming clients...');
      return self.clients.claim();
    })
  );
});

// Fetch: Network-first strategy for HTML/API, cache-first for static assets
self.addEventListener('fetch', (event) => {
  const url = new URL(event.request.url);

  // Skip non-GET requests
  if (event.request.method !== 'GET') return;

  // Skip API calls and external URLs - always go to network
  if (url.pathname.startsWith('/api') || url.origin !== self.location.origin) return;

  // For navigation requests (HTML pages): always network-first
  if (event.request.mode === 'navigate') {
    event.respondWith(
      fetch(event.request)
        .then((response) => {
          // Cache the latest version
          const clone = response.clone();
          caches.open(CACHE_NAME).then((cache) => cache.put(event.request, clone));
          return response;
        })
        .catch(() => {
          // Offline fallback: serve from cache
          return caches.match(event.request);
        })
    );
    return;
  }

  // For static assets (JS, CSS, images): stale-while-revalidate
  if (url.pathname.match(/\.(js|css|png|jpg|jpeg|svg|ico|woff2?)$/)) {
    event.respondWith(
      caches.match(event.request).then((cached) => {
        const fetchPromise = fetch(event.request).then((response) => {
          const clone = response.clone();
          caches.open(CACHE_NAME).then((cache) => cache.put(event.request, clone));
          return response;
        });
        return cached || fetchPromise;
      })
    );
    return;
  }
});

// Listen for skip waiting message from the client
self.addEventListener('message', (event) => {
  if (event.data && event.data.type === 'SKIP_WAITING') {
    self.skipWaiting();
  }
});

// --- Web Push da MI -----------------------------------------------------------
// Payload do backend: {title, body, icon, badge, tag, url,
// data:{url, alert_id, conversation_id}, actions:[{action, title}]}
// (ver backend/MI_INTELIGENCIA_PROATIVIDADE.md). Clicar abre a conversa.
self.addEventListener('push', (event) => {
  let payload = {};
  try { payload = event.data ? event.data.json() : {}; } catch (e) {
    payload = { title: 'MI', body: event.data ? event.data.text() : '' };
  }
  const url = (payload.data && payload.data.url) || payload.url || '/mi';
  const options = {
    body: payload.body || '',
    icon: payload.icon || '/icons/icon-192.png',
    badge: payload.badge || '/icons/icon-192.png',
    tag: payload.tag || 'mi-aviso',
    renotify: Boolean(payload.tag),
    data: { ...(payload.data || {}), url },
    actions: Array.isArray(payload.actions)
      ? payload.actions.slice(0, 2).map(a => ({
          action: String(a.action || a.id || 'abrir'),
          title: String(a.title || a.label || 'Abrir'),
        }))
      : [],
  };
  event.waitUntil(
    self.registration.showNotification(payload.title || 'MI — Mastermaq', options)
  );
});

self.addEventListener('notificationclick', (event) => {
  event.notification.close();
  const url = (event.notification.data && event.notification.data.url) || '/mi';
  const target = new URL(url, self.location.origin).href;
  event.waitUntil(
    self.clients.matchAll({ type: 'window', includeUncontrolled: true })
      .then((clients) => {
        for (const client of clients) {
          if (client.url === target && 'focus' in client) return client.focus();
        }
        const anyClient = clients.find(c => 'focus' in c && 'navigate' in c);
        if (anyClient) return anyClient.navigate(target).then(c => c && c.focus());
        return self.clients.openWindow(target);
      })
  );
});
