self.addEventListener('install',event=>self.skipWaiting());
self.addEventListener('activate',event=>event.waitUntil(self.clients.claim()));
// Do not cache authenticated pages or API responses.
self.addEventListener('fetch',event=>{});
