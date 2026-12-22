"use strict";
(()=>{
 const clearFailure=()=>{const area=document.querySelector("#auth-error");if(area)area.textContent="";};
 const failure=error=>{const area=document.querySelector("#auth-error");if(area)area.textContent=error.message||"Η σύνδεση δεν ολοκληρώθηκε.";};
 const post=(path,data)=>window.Techmerion.sendJSON(path,data);
 // The PIN: six digits, checked here first so a slip of the finger costs no try on the server.
 const PIN=/^[0-9]{6}$/;
 const PIN_FORMAT="Το PIN είναι 6 ψηφία, μόνο αριθμοί.";
 // Return to the deep link that sent the person here; only paths inside a business space or the office's own pages
 // (/office/…, as apps/accounts/views.py _next_path), never another site.
 // With the plain query the server kept (core.http.return_path).
 const nextPath=()=>{const next=new URLSearchParams(location.search).get("next")||"";if(!/^(\/b\/[0-9a-f-]{36}|\/office)\/[A-Za-z0-9_\/.-]*(\?[A-Za-z0-9_.:=&%~-]{1,1200})?$/.test(next)||next.split("?")[0].includes(".."))return "/";
  // The browser keeps the link's #anchor (for example #update-<id>) across the redirect; keep it if it is plain.
  return /^#[A-Za-z0-9_-]{1,80}$/.test(location.hash)?next+location.hash:next;};
 // Sign-in: the device key cookie goes by itself, the person types the PIN. One sign-in at a time.
 const login=document.querySelector("#pin-login"),idle=document.querySelector("#not-activated");
 // No PIN is asked of a device that has no working key: the page says how it is activated instead.
 const notActivated=()=>{idle.querySelector(/TechmerionOne\//.test(navigator.userAgent)?"[data-in-app]":"[data-in-browser]").hidden=false;
  login.hidden=true;const note=document.querySelector("#pin-note");if(note)note.hidden=true;idle.hidden=false;};
 login?.addEventListener("submit",async event=>{event.preventDefault();const button=login.querySelector("button"),field=login.elements.pin;clearFailure();
  if(!PIN.test(field.value)){failure(new Error(PIN_FORMAT));field.focus();return;}
  button.disabled=true;try{await post("/auth/login/",{pin:field.value});location.assign(nextPath());}
  catch(e){failure(e);field.value="";
   // Locked by this try, or locked/unapproved already: the form goes at once and the reason stays, with what to do
   // next. It stayed, its button live and its field focused, asking for a PIN no try could use (finding 11).
   if(idle&&(e.code==="device_locked_pin"||e.code==="device_revoked"||e.code==="device_not_approved")){notActivated();return;}
   field.focus();button.disabled=false;}});
 // A device with no working key (never activated here, or locked) has no PIN to ask for: the page says how it is
 // activated instead. The key travels to /auth/ only, so the page asks there; if that fails, the
 // PIN field stays, as before.
 if(login&&idle)fetch("/auth/device/",{credentials:"same-origin",cache:"no-store",headers:{"Accept":"application/json"}})
  .then(response=>response.ok?response.json():null).then(state=>{if(state&&state.activated===false)notActivated();}).catch(()=>{});
 const activation=document.querySelector("#activation");const fragment=new URLSearchParams(location.hash.slice(1));
 // The link's secret stays out of request URLs, referrers, history and server access logs. The tab keeps it
 // (sessionStorage: this tab only, gone when it closes) so a reload does not lose the activation.
 const slot="techmerion-activation:"+(activation?.dataset.invitation||"");let ticket=fragment.get("ticket");
 try{if(ticket&&activation)sessionStorage.setItem(slot,ticket);else if(activation)ticket=sessionStorage.getItem(slot);}catch(_){}
 if(fragment.get("ticket"))history.replaceState(null,"",location.pathname);
 const forget=()=>{try{sessionStorage.removeItem(slot);}catch(_){}};
 // In a browser on Windows, the link can go to the installed Windows app instead, which then holds the device's key.
 const handoff=document.querySelector("#open-in-app");
 if(handoff&&ticket&&/Windows NT/.test(navigator.userAgent)&&!/TechmerionOne\//.test(navigator.userAgent)){
  handoff.querySelector("[data-handoff]").href="techmerion-one://activate/"+activation.dataset.invitation+"/"+ticket;handoff.hidden=false;}
 // On a Mac, Safari's web app in the Dock holds the device's key apart from the browser. An iPad says Macintosh too, but has touch.
 const mac=document.querySelector("#on-mac");
 if(mac&&ticket&&/Macintosh/.test(navigator.userAgent)&&navigator.maxTouchPoints<2)mac.hidden=false;
 // Activation in two steps: «Αποδέχομαι και ενεργοποιώ» with the version of the terms shown on this page, then the PIN
 // chosen for this device, typed twice. A browser that already is the person's device, signed in, is asked for none.
 const form=document.querySelector("#activation-form"),pinForm=document.querySelector("#pin-form");let started=null;
 // On Windows, where the app is offered, the page has no form of its own (the app activates): without the link's
 // secret it has nothing to hand over, and says so.
 if(activation&&!form&&!ticket)failure(new Error("Ανοίξτε τον πλήρη σύνδεσμο που σας έστειλε το γραφείο."));
 const choosePin=()=>{form.hidden=true;pinForm.hidden=false;pinForm.elements.pin.focus();};
 const finish=async(pin,repeat)=>{await post("/auth/activation/pin/",{activation_id:started.activation_id,pin,repeat,label:form.elements.label.value});
  forget();location.assign("/");};
 form?.addEventListener("submit",async event=>{event.preventDefault();const button=form.querySelector("button");button.disabled=true;clearFailure();try{
  if(!ticket)throw new Error("Ανοίξτε τον πλήρη σύνδεσμο που σας έστειλε το γραφείο.");
  started=await post("/auth/activation/start/",{invitation_id:activation.dataset.invitation,token:ticket,terms_version:activation.dataset.terms});
  if(!started.known_device){choosePin();return;}
  try{await finish();}catch(e){if(e.code==="pin_format"){choosePin();return;}throw e;}  // no longer that device: a PIN after all
 }catch(e){failure(e);button.disabled=false;}});
 pinForm?.addEventListener("submit",async event=>{event.preventDefault();const button=pinForm.querySelector("button"),fields=pinForm.elements;clearFailure();
  if(!PIN.test(fields.pin.value)){failure(new Error(PIN_FORMAT));fields.pin.focus();return;}
  if(fields.repeat.value!==fields.pin.value){failure(new Error("Τα δύο PIN δεν είναι ίδια. Γράψτε το ίδιο PIN και στα δύο πεδία."));
   fields.repeat.value="";fields.repeat.focus();return;}
  button.disabled=true;try{await finish(fields.pin.value,fields.repeat.value);}catch(e){failure(e);button.disabled=false;}});
})();
