// Minimal service worker so the panel can be installed as an app. Always uses the network (live data).
self.addEventListener('install', e => self.skipWaiting());
self.addEventListener('activate', e => self.clients.claim());
self.addEventListener('fetch', e => {});
