// Only shows notifications. No offline cache: numbers must always come from the server.
self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', e => e.waitUntil(self.clients.claim()));
self.addEventListener('push', e => {
  let d = {};
  try { d = e.data.json(); } catch (_) {}
  e.waitUntil(self.registration.showNotification(d.title || 'Dream Academy', {
    body: d.body || '', tag: d.tag, renotify: !!d.tag, lang: d.lang, dir: d.lang === 'ar' ? 'rtl' : 'ltr', icon: '/static/icon-192.png'}));
});
self.addEventListener('notificationclick', e => {
  e.notification.close();
  e.waitUntil(self.clients.matchAll({type: 'window', includeUncontrolled: true}).then(open => {
    const w = open.find(c => new URL(c.url).pathname.startsWith('/portal'));
    return w ? w.focus().then(c => c.navigate('/portal')).catch(() => {}) : self.clients.openWindow('/portal');
  }));
});
