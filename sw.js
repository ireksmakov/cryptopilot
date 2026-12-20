// Production worker: fresh HTML, no offline copies of authenticated responses.
// Keep the existing worker URL/scope to migrate already installed applications.
const production=self.location.hostname==='cryptopilot.fizmat-course.com';
const legacy='cryptopilot-v1';
if(production){
  self.addEventListener('install',event=>event.waitUntil(self.skipWaiting()));
  self.addEventListener('activate',event=>event.waitUntil((async()=>{
    await caches.delete(legacy);
    await self.clients.claim();
  })()));
  self.addEventListener('fetch',event=>{
    const url=new URL(event.request.url);
    if(event.request.method==='GET'&&event.request.mode==='navigate'&&url.origin===self.location.origin&&(url.pathname==='/'||url.pathname==='/index.html')){
      event.respondWith(fetch(event.request,{cache:'no-store'}));
    }
  });
}else{
  // Preserve the existing offline behavior for the non-production demo.
  self.addEventListener('install',event=>event.waitUntil(caches.open(legacy).then(c=>c.addAll(['./','./index.html','./manifest.json','./icon.svg']))));
  self.addEventListener('fetch',event=>{if(event.request.method==='GET'&&new URL(event.request.url).origin===self.location.origin)event.respondWith(fetch(event.request).catch(()=>caches.match(event.request)))});
}
