"use strict";
// Push ONLY. Intentionally no fetch handler, CacheStorage or offline signed-in pages.
// A deadline's notice that reached the phone after it stopped being true (off for a day) says only that there is news.
self.addEventListener("push",event=>{let data;try{data=event.data.json();}catch(_){return;}const late=data.expires&&Date.now()>Number(data.expires);event.waitUntil(self.registration.showNotification("Τεκμήριον",{body:String(!late&&data.body||"Ανοίξτε τον χώρο σας για νέα ενημέρωση."),data:{path:data.path}}));});
self.addEventListener("notificationclick",event=>{event.notification.close();const path=String(event.notification.data?.path||"/");const target=new URL(path,self.location.origin);if(target.origin!==self.location.origin||!target.pathname.startsWith("/b/"))return;event.waitUntil(clients.openWindow(target.href));});
