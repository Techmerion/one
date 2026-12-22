"use strict";
// The CSRF cookie is __Host-csrftoken in production (config/settings.py), csrftoken on localhost; the __Host- one first.
const cookie=name=>document.cookie.split("; ").find(x=>x.startsWith(name+"="))?.split("=").slice(1).join("=");
const csrf=()=>decodeURIComponent(cookie("__Host-csrftoken")??cookie("csrftoken")??"");
// A form's own address: a field or button named "action" hides the action property, and the post went to «[object …]».
const actionOf=form=>form.getAttribute("action")||location.href;
const feedback=(message,error=false)=>{const box=document.querySelector("#feedback");if(!box)return;box.textContent=message;box.hidden=false;box.classList.toggle("error",error);};
// A failed connection does not establish whether the server received the request. Keep the draft and its send code.
const connectionFailure=()=>{throw new Error("Δεν λάβαμε επιβεβαίωση από τον διακομιστή. Ελέγξτε τη σύνδεσή σας και δοκιμάστε ξανά.");};
// The notice closes with a tap on it or with Escape.
document.addEventListener("click",event=>{if(event.target.closest?.("#feedback"))event.target.closest("#feedback").hidden=true;});
document.addEventListener("keydown",event=>{if(event.key==="Escape"){const box=document.querySelector("#feedback");if(box)box.hidden=true;}});
const TOO_BIG="Τα αρχεία μαζί ξεπερνούν τα 64 MB μιας αποστολής. Στείλτε τα σε μικρότερες ομάδες.";
// An answer that is not the app's own (cut on the way, or an error page of the server in front of it) is never read as
// done, and never shown as the browser's parsing error. A refusal (4xx) changed nothing; after anything
// else what was asked may or may not have been done, and the page says so.
const NOT_DONE="Η ενέργεια δεν ολοκληρώθηκε.";
const UNSURE="Ο διακομιστής δεν έστειλε ολόκληρη απάντηση, οπότε δεν γνωρίζουμε αν η ενέργεια έγινε. Ανανεώστε τη σελίδα και ελέγξτε πριν τη στείλετε ξανά.";
const ONCE={key:" Αν το κλειδί εκδόθηκε, δεν μπορεί να εμφανιστεί ξανά: μετά την ανανέωση ανακαλέστε το από τη λίστα των κλειδιών και εκδώστε νέο."};
const answerOf=async response=>{let result=null;try{result=await response.json();}catch(_){}
 if(result&&typeof result==="object"&&!Array.isArray(result))return result;
 throw new Error(response.status===413?TOO_BIG:response.status>=400&&response.status<500?NOT_DONE:UNSURE);};
async function sendJSON(path,data){const response=await fetch(path,{method:"POST",credentials:"same-origin",cache:"no-store",headers:{"Content-Type":"application/json","X-CSRFToken":csrf(),"Accept":"application/json"},body:JSON.stringify(data)}).catch(connectionFailure);const result=await answerOf(response);if(!response.ok)throw Object.assign(new Error(result.message||result.error||NOT_DONE),{code:result.error});return result;}
window.Techmerion={sendJSON,csrf,feedback};try{const flash=sessionStorage.getItem("techmerion-flash");if(flash){sessionStorage.removeItem("techmerion-flash");feedback(flash);setTimeout(()=>{const box=document.querySelector("#feedback");if(box&&box.textContent===flash)box.hidden=true;},6000);}}catch(_){}
// A recording counts only once it has stopped and its file exists; until then Send waits.
let recordedFile=null,recorder=null,mediaStream=null,recordTimer=null,recordingBusy=false;
// Where the clipboard is refused the text is selected instead, said for a phone as much as a computer.
const SELECTED="Επιλέχθηκε. Αντιγράψτε το όπως κάθε κείμενο στη συσκευή σας.";
const copyText=async(input)=>{try{await navigator.clipboard.writeText(input.value);feedback("Αντιγράφηκε.");}catch(_){input.focus();input.select();feedback(SELECTED);}};
function linkPanel(result){const box=document.createElement("div");box.className="link-panel";const head=document.createElement("p");
 head.className=result.email?.status||"";head.textContent=result.email?.message||"Ο σύνδεσμος ενεργοποίησης:";
 const row=document.createElement("div");row.className="copy-row";const input=document.createElement("input");input.readOnly=true;input.value=result.activation_url;input.setAttribute("aria-label","Σύνδεσμος ενεργοποίησης");
 const button=document.createElement("button");button.type="button";button.className="secondary";button.textContent="Αντιγραφή";button.addEventListener("click",()=>copyText(input));row.append(input,button);
 const note=document.createElement("small");note.textContent="Δώστε τον μόνο στον ίδιο τον άνθρωπο. Λειτουργεί μία φορά και λήγει σε 3 ημέρες.";box.append(head,row,note);
 if(result.open&&result.open.startsWith("/")){const link=document.createElement("a");link.href=result.open;link.textContent="Άνοιγμα του πελάτη →";box.append(link);}
 return box;}
function secretPanel(secret){const box=document.createElement("div");box.className="link-panel";const head=document.createElement("p");head.textContent="Το νέο κλειδί:";
 const row=document.createElement("div");row.className="copy-row";const input=document.createElement("input");input.readOnly=true;input.value=secret;input.setAttribute("aria-label","Το νέο κλειδί");
 const button=document.createElement("button");button.type="button";button.className="secondary";button.textContent="Αντιγραφή";button.addEventListener("click",()=>copyText(input));row.append(input,button);
 const note=document.createElement("small");note.textContent="Φαίνεται μόνο τώρα. Βάλτε το στον αυτοματισμό ή στον βοηθό σας και μην το στέλνετε με email ή μήνυμα. Ανανεώστε τη σελίδα για να το δείτε στη λίστα.";box.append(head,row,note);return box;}
document.addEventListener("submit",async event=>{const form=event.target;if(!form.matches("form[data-async]"))return;
 event.preventDefault();if(form.dataset.pending)return;
 // Pending from here: a file dropped or pasted, another reply chosen or a second press while its name is worked out
 // waits too.
 form.dataset.pending="1";const stop=()=>{delete form.dataset.pending;};
 const data=new FormData(form);if(event.submitter?.name)data.set(event.submitter.name,event.submitter.value);
 if(form.id==="message-form"){if(recordingBusy){stop();feedback("Τελειώστε πρώτα την ηχογράφηση και περιμένετε να εμφανιστεί.",true);return;}if(recordedFile)data.set("file",recordedFile);}
 // Its code (client_reference, from the page) goes with it: pressed again after a lost answer, the same files or words
 // are the sending already received; choosing others gives a new code (afresh, below).
 // One request carries at most 64 MB of files (the edge refuses more): said before anything is sent.
 if([...data.values()].reduce((sum,v)=>sum+(v instanceof File?v.size:0),0)>64*1024*1024){stop();feedback(TOO_BIG,true);return;}
 // Its fields too, not only its buttons: words written while it went were lost with the reload after it.
 const buttons=[...form.elements].filter(el=>!el.disabled&&el.type!=="hidden");buttons.forEach(b=>b.disabled=true);
 // Pending: a file dropped or pasted, or another message replied to, while it goes would be lost with its answer
 //; they are refused until it is back.
 try{const once=ONCE[form.dataset.once]||"";const response=await fetch(actionOf(form),{method:"POST",body:data,credentials:"same-origin",cache:"no-store",headers:{"X-CSRFToken":csrf(),"Accept":"application/json"}}).catch(()=>{if(once)throw new Error(UNSURE+once);connectionFailure();});
  // Not the app's answer: the form and what its panel shows stay as they are, with what a form whose answer is shown
  // once (data-once) needs said.
  const result=await answerOf(response).catch(error=>{throw error.message===UNSURE?new Error(UNSURE+once):error;});
  if(!response.ok)throw new Error(result.message||result.error||NOT_DONE);
  if(form.dataset.once==="key"&&!(typeof result.secret==="string"&&result.secret))throw new Error(UNSURE+ONCE.key);
  if(result.redirect){const target=new URL(result.redirect,location.origin);if(target.origin===location.origin){try{sessionStorage.setItem("techmerion-flash",result.message||"Αποθηκεύτηκε.");}catch(_){}
   // The same page at one of its sections (e.g. office/dates/#new-payment): assigning it only scrolls there, so the page loads
   // again, with the form emptied (a browser that keeps fields across a reload kept what was just sent).
   if(target.pathname===location.pathname&&target.search===location.search){form.reset();history.replaceState(history.state,"",target.href);location.reload();}else location.assign(target.href);}else throw new Error("Μη επιτρεπόμενος προορισμός.");return;}
  // A form that sends back what its page showed (`seen`, a task's form) shows from now on what was just saved: the
  // page is not loaded again, which emptied a note being written on it.
  if(typeof result.seen==="string"&&form.elements.seen)form.elements.seen.value=result.seen;
  if(typeof result.status_label==="string"){const badge=form.closest(".card")?.querySelector(".badge");if(badge)badge.textContent=result.status_label;}
  feedback(result.message||"Αποθηκεύτηκε.");const out=form.parentElement.querySelector(".form-result")||form.closest("section,.card")?.querySelector(".form-result");if(out)out.replaceChildren();
  // A new link: whether its email went, and the link itself to copy and hand over another way (never raw JSON).
  if(result.activation_url){const panel=linkPanel(result);if(out)out.replaceChildren(panel);else form.after(panel);}
  // A new key of the office (Ρυθμίσεις γραφείου): shown here once, to copy, never kept anywhere else.
  if(result.secret){const panel=secretPanel(result.secret);if(out)out.replaceChildren(panel);else form.after(panel);form.reset();afresh(form);}
 }catch(error){feedback(error.message,true);}finally{delete form.dataset.pending;buttons.forEach(b=>b.disabled=false);}
});
const WAIT_SENDING="Περιμένετε να σταλεί πρώτα το προηγούμενο.";
// A form keeps its code only while what it carries stays the same: other words, another file or recording, or another
// message replied to get a new one; the same one sent again keeps it.
const afresh=form=>{const code=form?.elements?.client_reference;if(code)code.value=crypto.randomUUID();};
document.addEventListener("change",event=>afresh(event.target.form));
document.addEventListener("input",event=>{if(event.target.form?.id==="message-form")afresh(event.target.form);});
document.querySelectorAll("form[data-pack-form]").forEach(form=>form.addEventListener("submit",event=>{
 // «Λήψη όλων»: every file on the page that downloads (50 at most, as a ZIP takes); otherwise the ticked ones.
 const every=event.submitter?.hasAttribute("data-all");
 const ids=[...form.querySelectorAll(every?"input[name=selected]:not(:disabled)":"input[name=selected]:checked")].map(x=>x.value).slice(0,50);
 if(!ids.length){event.preventDefault();feedback(every?"Δεν υπάρχει αρχείο για λήψη.":"Επιλέξτε τουλάχιστον ένα έγγραφο.",true);return;}form.elements.ids.value=JSON.stringify(ids);
}));
const recordButton=document.querySelector("#record-voice"),stopButton=document.querySelector("#stop-voice");
const recordingFailure=error=>({
 NotAllowedError:"Δεν δόθηκε άδεια για το μικρόφωνο. Πατήστε ξανά «Ηχογράφηση» και επιτρέψτε τη χρήση του ή επισυνάψτε ηχητικό αρχείο.",
 NotFoundError:"Δεν βρέθηκε μικρόφωνο. Συνδέστε ένα μικρόφωνο και δοκιμάστε ξανά ή επισυνάψτε ηχητικό αρχείο.",
 NotReadableError:"Το μικρόφωνο δεν είναι διαθέσιμο. Ελέγξτε αν το χρησιμοποιεί άλλη εφαρμογή και δοκιμάστε ξανά.",
 NotSupportedError:"Η ηχογράφηση δεν υποστηρίζεται εδώ. Μπορείτε να επισυνάψετε ηχητικό αρχείο.",
 AbortError:"Η ηχογράφηση δεν ξεκίνησε. Δοκιμάστε ξανά ή επισυνάψτε ηχητικό αρχείο."
}[error.name]||"Η ηχογράφηση δεν ολοκληρώθηκε. Δοκιμάστε ξανά ή επισυνάψτε ηχητικό αρχείο.");
recordButton?.addEventListener("click",async()=>{
 // Busy at the press, before the browser answers: a second press while it asked for the microphone started a second
 // recorder, and the first one's microphone stayed on.
 if(recordingBusy)return;recordingBusy=true;const oldFeedback=document.querySelector("#feedback");if(oldFeedback)oldFeedback.hidden=true;
 try{if(!navigator.mediaDevices?.getUserMedia||!window.MediaRecorder)throw new DOMException("Recording unavailable","NotSupportedError");
  mediaStream=await navigator.mediaDevices.getUserMedia({audio:true});
  // One attachment at a time: a new recording replaces an earlier one and a chosen file, and no file can be chosen
  // until the recording has stopped and exists (a file chosen meanwhile was replaced by it).
  recordedFile=null;document.querySelector("#record-preview").hidden=true;const picked=document.querySelector("#message-form input[type=file]");if(picked){picked.value="";picked.disabled=true;}
  const mime=["audio/webm;codecs=opus","audio/mp4","audio/ogg;codecs=opus"].find(x=>MediaRecorder.isTypeSupported(x));
  recorder=new MediaRecorder(mediaStream,mime?{mimeType:mime}:{});let chunks=[];let total=0;
  recorder.ondataavailable=e=>{if(e.data.size){chunks.push(e.data);total+=e.data.size;if(total>30*1024*1024&&recorder.state==="recording")recorder.stop();}};
  recorder.onstop=()=>{clearTimeout(recordTimer);mediaStream.getTracks().forEach(t=>t.stop());const blob=new Blob(chunks,{type:recorder.mimeType});const ext=recorder.mimeType.includes("mp4")?"m4a":recorder.mimeType.includes("ogg")?"ogg":"webm";const stamp=new Date().toLocaleString("sv-SE",{timeZone:"Europe/Athens"}).slice(0,16).replace(":",".");recordedFile=new File([blob],`Φωνητικό ${stamp}.${ext}`,{type:blob.type});afresh(document.querySelector("#message-form"));const audio=document.querySelector("#record-preview");if(audio.dataset.objectUrl)URL.revokeObjectURL(audio.dataset.objectUrl);audio.src=audio.dataset.objectUrl=URL.createObjectURL(blob);audio.hidden=false;recordButton.hidden=false;stopButton.hidden=true;document.querySelector("#record-status").textContent="Ακούστε την ηχογράφηση και πατήστε Αποστολή. Δεν έχει αποσταλεί ακόμη.";recordingBusy=false;if(picked)picked.disabled=false;};
  recorder.start(1000);recordTimer=setTimeout(()=>{if(recorder.state==="recording")recorder.stop();},300000);recordButton.hidden=true;stopButton.hidden=false;document.querySelector("#record-status").textContent="Ηχογράφηση σε εξέλιξη — έως 5 λεπτά.";
 }catch(error){recordingBusy=false;const picked=document.querySelector("#message-form input[type=file]");if(picked)picked.disabled=false;mediaStream?.getTracks().forEach(t=>t.stop());feedback(recordingFailure(error),true);}
});
document.querySelector("#message-form input[type=file]")?.addEventListener("change",event=>{if(event.target.files.length&&recordedFile){recordedFile=null;document.querySelector("#record-preview").hidden=true;document.querySelector("#record-status").textContent="Θα σταλεί το αρχείο που επιλέξατε, όχι η ηχογράφηση.";}});
stopButton?.addEventListener("click",()=>{if(recorder?.state==="recording")recorder.stop();});
window.addEventListener("pagehide",()=>{clearTimeout(recordTimer);mediaStream?.getTracks().forEach(t=>t.stop());recordedFile=null;});
const chat=document.querySelector("#chat");let seen=new Set();
if(chat){const history=chat.querySelector(".chat-history");history.scrollTop=history.scrollHeight;
 // A notice's message is shown, not the newest.
 try{const target=location.hash.startsWith("#message-")&&document.getElementById(decodeURIComponent(location.hash.slice(1)));if(target&&history.contains(target))target.scrollIntoView({block:"center"});}catch(_){}
 // Read only when it is seen: a tab in the background, or a screen locked, reads nothing; it is looked at
 // again once the page shows.
 const observer=new IntersectionObserver(entries=>entries.forEach(entry=>{const id=entry.target.dataset.messageId;if(entry.isIntersecting&&!seen.has(id)&&document.visibilityState==="visible"){seen.add(id);sendJSON(`/b/${document.body.dataset.business}/messages/${id}/read/`,{}).catch(()=>{seen.delete(id);observer.unobserve(entry.target);});}}),{root:history,threshold:.8});
 const observe=()=>history.querySelectorAll("[data-unread]").forEach(x=>observer.observe(x));observe();
 document.addEventListener("visibilitychange",()=>{if(document.visibilityState==="visible")history.querySelectorAll("[data-unread]").forEach(x=>{if(!seen.has(x.dataset.messageId)){observer.unobserve(x);observer.observe(x);}});});
 // When the feed changed, each bubble it returns is drawn again (one rule: a bubble's own mark missed a change of
 // conversation), but a recording it plays is moved into the new one, in the same turn, so it plays on
 //.
 const redraw=(shown,bubble)=>{observer.unobserve(shown);const playing=shown.querySelector("audio"),slot=bubble.querySelector("audio");if(playing&&slot&&playing.getAttribute("src")===slot.getAttribute("src"))slot.replaceWith(playing);shown.replaceWith(bubble);};
 const bubbleFor=message=>{const box=document.createElement("template");box.innerHTML=message.html.trim();return box.content.firstElementChild;};
 // What an open conversation shows is what the feed says this person may read now:
 // a bubble that left the set goes, its file's name with it. The owner who switched to separate conversations kept
 // reading the others' messages in a tab left open. Inside the feed's own stretch of time, a bubble the feed does not
 // return goes; older ones stay while the rule the page was drawn under holds (the page showed them rightly, and the
 // feed returns the newest only), and go when it changed (`view`) or the feed says it holds everything (`older` false).
 const EMPTY="Η συνεργασία μας ξεκινά από το πρώτο σας μήνυμα.",MOVED="Η συνομιλία άλλαξε. Ανοίξτε ξανά τα πρόσφατα μηνύματα.",LOST="Η πρόσβασή σας σε αυτή τη συνομιλία άλλαξε. Ανανεώστε τη σελίδα.";
 const stopAudio=box=>{box.querySelectorAll("audio").forEach(a=>{try{a.pause();}catch(_){}a.removeAttribute("src");try{a.load();}catch(_){}});};
 const drop=shown=>{observer.unobserve(shown);stopAudio(shown);const reply=document.querySelector("#reply-to");if(reply&&reply.value===shown.dataset.messageId){reply.value="";const target=document.querySelector("#reply-target");if(target)target.hidden=true;}shown.remove();};
 const say=words=>{if(history.querySelector(".bubble,.empty"))return;const line=document.createElement("p");line.className="empty";line.textContent=words;history.append(line);};
 const olderLink=()=>history.querySelector('a.older[href^="?before="]');
 const clearAccess=()=>{history.querySelectorAll(".bubble").forEach(drop);history.querySelectorAll("a.older").forEach(link=>link.remove());chat.dataset.state="";const line=history.querySelector(".empty");if(line)line.textContent=LOST;else say(LOST);};
 const settle=data=>{const turned=Boolean(data.view&&data.view!==chat.dataset.view);if(data.view)chat.dataset.view=data.view;
  const fresh=data.messages.map(bubbleFor),ids=new Set(fresh.map(bubble=>bubble.id)),from=fresh.length?Date.parse(fresh[0].dataset.at):-Infinity,whole=turned||!data.older;
  history.querySelectorAll(".bubble").forEach(shown=>{if(!ids.has(shown.id)&&(whole||!(Date.parse(shown.dataset.at)<from)))drop(shown);});
  if(fresh.length)history.querySelector(".empty")?.remove();
  for(const bubble of fresh){const shown=document.getElementById(bubble.id);if(shown)redraw(shown,bubble);else history.append(bubble);}
  // In the feed's order: a message let in again by the rule is older than ones already shown.
  const order=[...history.querySelectorAll(".bubble")].filter(bubble=>ids.has(bubble.id));if(order.some((bubble,place)=>bubble!==fresh[place]))fresh.forEach(bubble=>history.append(bubble));
  if(turned){let link=olderLink();if(data.older&&fresh.length){if(!link){link=document.createElement("a");link.className="older";link.textContent="Παλαιότερα μηνύματα";history.prepend(link);}link.setAttribute("href","?before="+data.messages[0].id);}else link?.remove();}
  say(EMPTY);};
 // An older page has no feed: when the rule it was drawn under changed, its messages go and it says where to look.
 const unsettle=data=>{if(!data.view||data.view===chat.dataset.view)return;chat.dataset.view=data.view;history.querySelectorAll(".bubble").forEach(drop);olderLink()?.remove();say(MOVED);};
 // One answer at a time, and none waited for longer than 20 seconds: an answer that came late drew an older state
 // over a newer one. Confirmed loss of access (401/403/404) clears displayed history and stops playback while leaving
 // drafts intact; transient network or server failures keep the existing view.
 let polling=false;
 const poll=async()=>{if(polling||document.visibilityState!=="visible"||!chat.dataset.watch)return;polling=true;const stop=new AbortController(),clock=setTimeout(()=>stop.abort(),20000);
  try{const feed=chat.dataset.feed,response=await fetch(feed?feed+(chat.dataset.state?"?state="+chat.dataset.state:""):chat.dataset.watch+"?peek=1",{cache:"no-store",credentials:"same-origin",headers:{"Accept":"application/json"},signal:stop.signal}).catch(connectionFailure);
   if(response.status===401||response.status===403||response.status===404){clearAccess();return;}
   if(!response.ok)return;const data=await response.json();
   if(!feed){unsettle(data);return;}
   if(data.unchanged){chat.dataset.state=data.state;return;}
   const atBottom=history.scrollHeight-history.scrollTop-history.clientHeight<40;settle(data);chat.dataset.state=data.state;observe();if(atBottom)history.scrollTop=history.scrollHeight;}
  catch(_){/* Message history remains available; no fabricated receipt. */}
  finally{clearTimeout(clock);polling=false;}};
 // Looked at again: asked at once, not up to eight seconds later.
 document.addEventListener("visibilitychange",()=>{poll();});
 const timer=setInterval(()=>{observe();poll();},8000);  // observe(): a failed receipt is tried again
 window.addEventListener("pagehide",()=>{clearInterval(timer);observer.disconnect();});
}
document.querySelector(".sidebar nav a[aria-current=page]")?.scrollIntoView({block:"nearest",inline:"center"});// A pasted file goes to one form only: the only one on the page, else the one last used.
let pasteZone=null;document.querySelectorAll("[data-drop]").forEach(zone=>{const input=zone.querySelector("input[type=file]");const take=files=>{if(files?.length&&(input.disabled||input.form?.dataset.pending)){feedback(WAIT_SENDING,true);return;}if(files?.length){const most=input.multiple?10:1;if(files.length>most){feedback(most>1?"Έως 10 αρχεία ή σελίδες κάθε φορά. Επιλέξτε λιγότερα.":"Ένα αρχείο κάθε φορά.",true);return;}const list=new DataTransfer();for(const file of files)list.items.add(file);input.files=list.files;input.dispatchEvent(new Event("change",{bubbles:true}));zone.classList.add("has-file");}};zone.addEventListener("dragover",event=>{event.preventDefault();zone.classList.add("over");});zone.addEventListener("dragleave",()=>zone.classList.remove("over"));zone.addEventListener("drop",event=>{event.preventDefault();zone.classList.remove("over");take(event.dataTransfer.files);});zone.closest("form")?.addEventListener("pointerdown",()=>{pasteZone=zone;});zone.closest("form")?.addEventListener("focusin",()=>{pasteZone=zone;});zone.take=take;});document.addEventListener("paste",event=>{const zones=document.querySelectorAll("[data-drop]");(zones.length===1?zones[0]:pasteZone)?.take(event.clipboardData?.files);});
// The Windows app (WebView2) has no web push service: there, notices come by email and show on this page.
if(/TechmerionOne\//.test(navigator.userAgent)&&document.querySelector("#enable-push")){document.querySelector("#enable-push").hidden=true;document.querySelector("#push-in-app").hidden=false;}
document.querySelector("#enable-push")?.addEventListener("click",async()=>{try{
 if(!("serviceWorker" in navigator)||!window.PushManager)throw new Error("Οι ειδοποιήσεις δεν υποστηρίζονται σε αυτόν τον browser.");
 if(await Notification.requestPermission()!=="granted")throw new Error("Δεν δόθηκε άδεια ειδοποιήσεων.");
 const key=document.querySelector("#enable-push").dataset.key;if(!key)throw new Error("Δεν έχει ρυθμιστεί η υπηρεσία Web Push.");
 const padding="=".repeat((4-key.length%4)%4),raw=atob((key+padding).replace(/-/g,"+").replace(/_/g,"/"));
 const registration=await navigator.serviceWorker.register("/push-worker.js",{scope:"/"});await navigator.serviceWorker.ready;
 const subscription=await registration.pushManager.subscribe({userVisibleOnly:true,applicationServerKey:Uint8Array.from(raw,c=>c.charCodeAt(0))});
 await sendJSON(`/b/${document.body.dataset.business}/channels/push/`,{kind:"webpush",address:subscription.toJSON()});feedback("Οι ειδοποιήσεις ενεργοποιήθηκαν.");
 }catch(e){feedback(e.message,true);}});

document.addEventListener("click",event=>{const button=event.target.closest("[data-reply-to]");if(!button)return;if(document.querySelector("#message-form")?.dataset.pending){feedback(WAIT_SENDING,true);return;}document.querySelector("#reply-to").value=button.dataset.replyTo;afresh(document.querySelector("#message-form"));const target=document.querySelector("#reply-target");target.textContent="Απάντηση προς: "+button.dataset.replyAuthor;target.hidden=false;document.querySelector("#message-form textarea").focus();});
// ⓘ explanations: on hover and keyboard focus by the stylesheet; a tap opens and closes one. Kept inside the window.
const placeTip=tip=>{const text=tip.querySelector(".tip-text");if(!text)return;tip.classList.remove("below");text.style.setProperty("--shift","0px");if(text.getBoundingClientRect().top<8)tip.classList.add("below");const box=text.getBoundingClientRect();text.style.setProperty("--shift",(box.left<8?8-box.left:box.right>innerWidth-8?innerWidth-8-box.right:0)+"px");};
document.addEventListener("mouseover",event=>{const tip=event.target.closest?.(".tip");if(tip)placeTip(tip);});
document.addEventListener("focusin",event=>{const tip=event.target.closest?.(".tip");if(tip)placeTip(tip);});
document.addEventListener("click",event=>{const button=event.target.closest(".tip-button");document.querySelectorAll(".tip.open").forEach(tip=>{if(tip!==button?.parentElement)tip.classList.remove("open");});if(!button)return;event.preventDefault();button.parentElement.classList.remove("dismissed");button.parentElement.classList.toggle("open");placeTip(button.parentElement);});
// Escape closes the one shown by hover or focus too, until the pointer or focus leaves it.
document.addEventListener("keydown",event=>{if(event.key==="Escape")document.querySelectorAll(".tip").forEach(tip=>{if(tip.classList.contains("open")||tip.matches(":hover,:focus-within")){tip.classList.remove("open");tip.classList.add("dismissed");}});});
for(const kind of ["mouseout","focusout"])document.addEventListener(kind,event=>{const tip=event.target.closest?.(".tip");if(tip&&!tip.contains(event.relatedTarget))tip.classList.remove("dismissed");});
// Lists the office filters as it types: the name or the AFM, accents ignored, and optionally only those needing something.
const fold=value=>value.normalize("NFD").replace(/[\u0300-\u036f]/g,"").toLowerCase();
document.querySelectorAll("[data-filter]").forEach(input=>{const list=document.querySelector(input.dataset.filter);if(!list)return;const only=document.querySelector("[data-attention-only]");
 const rows=[...list.querySelectorAll("[data-search]")];rows.forEach(row=>row.dataset.search=fold(row.dataset.search));
 const apply=()=>{const query=fold(input.value.trim());let shown=0;for(const row of rows){const ok=(!query||row.dataset.search.includes(query))&&(!only?.checked||row.dataset.attention==="1");row.hidden=!ok;if(ok)shown++;}const none=document.querySelector(input.dataset.empty||"#none-found");if(none)none.hidden=shown>0||!rows.length;};
 input.addEventListener("input",apply);only?.addEventListener("change",apply);apply();});
document.addEventListener("click",event=>{const button=event.target.closest("[data-copy]");if(button)copyText(document.querySelector(button.dataset.copy));});
// A link or button that opens a folded form (e.g. «Νέα προθεσμία»), and the same when the page opens at its address.
const unfold=id=>{const box=id&&document.getElementById(id);if(box?.tagName==="DETAILS"){box.open=true;box.querySelector("input,textarea,select")?.focus();}};
document.addEventListener("click",event=>{const opener=event.target.closest("[data-open]");if(opener)unfold(opener.dataset.open);});try{unfold(decodeURIComponent(location.hash.slice(1)));}catch(_){}
// «Νέα αναφορά»: whether the file's name carries the client's AFM and the period, before anything is sent; a period
// in the name selects itself, and an empty title takes the name's words.
const PERIOD=/(?<!\d)(20\d{2}-(?:0[1-9]|1[0-2]|Q[1-4]))(?![\dA-Za-z])/;
document.querySelectorAll("form[data-publish]").forEach(form=>{const input=form.querySelector("input[type=file]"),hint=form.querySelector("[data-name-hint]"),select=form.elements.period,title=form.elements.title;if(!input||!hint||!select)return;
 const originalExample=hint.textContent,has=(name,token)=>new RegExp("(^|\\D)"+token+"(\\D|$)").test(name);
 const check=()=>{const name=input.files[0]?.name||"",example=originalExample.replace(PERIOD,select.value);
  delete form.dataset.nameMissing;if(!name){hint.textContent=example;hint.className="field-hint";return;}
  if(/\.(mp3|m4a|wav|ogg|webm)$/i.test(name)){hint.className="field-hint bad";hint.textContent="Τα φωνητικά στέλνονται από τη συνομιλία του πελάτη, όχι ως αναφορά.";return;}
  if(/\.(mp4|png|jpe?g)$/i.test(name)){hint.className="field-hint ok";hint.textContent="Βίντεο ή εικόνα: θα το δείτε ολόκληρο πριν από τη δημοσίευση. Δεν χρειάζεται ΑΦΜ στο όνομα.";return;}
  const afm=has(name,form.dataset.afm),found=name.match(PERIOD),period=select.value.length===4?has(name,select.value)&&!found:found?.[1]===select.value;
  const missing=[afm?"":"τον ΑΦΜ "+form.dataset.afm,period?"":"την περίοδο "+select.value].filter(Boolean);
  hint.className="field-hint "+(missing.length?"bad":"ok");if(missing.length)form.dataset.nameMissing=missing.join(" και ");
  hint.textContent=missing.length?"Το όνομα δεν γράφει "+missing.join(" και ")+". Αν δεν τα γράφει ούτε το κείμενο του αρχείου, η αναφορά θα σταματήσει στον έλεγχο. "+example:"Το όνομα γράφει τον ΑΦΜ και την περίοδο.";};
 input.addEventListener("change",()=>{const name=input.files[0]?.name||"",found=name.match(PERIOD);if(found&&[...select.options].some(o=>o.value===found[1]))select.value=found[1];
  if(name&&!title.value.trim())title.value=name.replace(/\.[^.]+$/,"").replace(PERIOD,"").replace(/(^|\D)\d{9}(?!\d)/g,"$1").replace(/[_]+/g," ").replace(/\s+/g," ").replace(/^[\s-]+|[\s-]+$/g,"");check();});
 select.addEventListener("change",check);
 // «Διορθώνει προηγούμενη;»: the period and the kind are the replaced report's; an empty title takes its title.
 const replaces=form.elements.replaces;replaces?.addEventListener("change",()=>{const old=replaces.selectedOptions[0]?.dataset;if(!old?.period)return;
  if(![...select.options].some(o=>o.value===old.period))select.add(new Option(old.period,old.period));select.value=old.period;form.elements.category.value=old.category;if(!title.value.trim())title.value=old.title;check();});
 // The red line alone let such a file go: it goes now on a second yes, before the sending handler runs.
 form.addEventListener("submit",event=>{const missing=form.dataset.nameMissing;if(missing&&!confirm("Το όνομα του αρχείου δεν γράφει "+missing+
  ". Αν δεν τα γράφει ούτε το κείμενο του αρχείου, η αναφορά θα σταματήσει στον έλεγχο. Να σταλεί παρ' όλα αυτά;")){event.preventDefault();event.stopPropagation();}});});
// The history check on the management page: the audit chain recomputed on the server, the answer in words.
document.querySelectorAll("[data-audit-verify]").forEach(button=>button.addEventListener("click",async()=>{const out=button.parentElement.querySelector(".audit-result");
 button.disabled=true;out.className="audit-result";out.textContent="Ελέγχεται…";
 try{const response=await fetch(button.dataset.auditVerify,{credentials:"same-origin",cache:"no-store",headers:{"Accept":"application/json"}}).catch(connectionFailure);const result=await response.json().catch(()=>null);
  if(!response.ok||typeof result?.valid!=="boolean")throw new Error(result?.message||"Ο έλεγχος δεν ολοκληρώθηκε. Δοκιμάστε ξανά.");out.classList.add(result.valid?"ok":"late");
  out.textContent=result.valid?`Ακέραιο: ελέγχθηκαν ${result.checked} εγγραφές.`:`Η αλυσίδα σπάει στην εγγραφή ${result.checked}. Μην αλλάξετε τίποτα και ενημερώστε τον υπεύθυνο ασφαλείας.`;
 }catch(error){out.classList.add("late");out.textContent=error.message;}finally{button.disabled=false;}}));
// A payment's amount or code. Where the clipboard is refused the text is selected instead.
document.addEventListener("click",async event=>{const button=event.target.closest("[data-copy-value]");if(!button)return;try{await navigator.clipboard.writeText(button.dataset.copyValue);feedback(button.dataset.copied||"Αντιγράφηκε.");}catch(_){let plain=button.parentElement.querySelector("input.copy-plain");if(!plain){plain=document.createElement("input");plain.readOnly=true;plain.className="copy-plain";plain.value=button.dataset.copyValue;plain.setAttribute("aria-label",button.getAttribute("aria-label")||"Τιμή");button.after(plain);}plain.focus();plain.select();feedback(SELECTED);}});
// The composer: a deadline or a message, to the clients ticked; only the chosen kind's fields go.
document.querySelectorAll("form.compose").forEach(form=>{const sections=form.querySelectorAll("[data-kind]");
 const show=()=>{const kind=form.querySelector("input[name=kind]:checked")?.value;sections.forEach(box=>{const on=box.dataset.kind===kind;box.hidden=!on;box.querySelectorAll("input,textarea,select").forEach(field=>{field.disabled=!on;});});};
 form.querySelectorAll("input[name=kind]").forEach(radio=>radio.addEventListener("change",show));show();
 const boxes=[...form.querySelectorAll("input[name=clients]")],all=form.querySelector("[data-select-all]"),picked=form.querySelector("[data-picked]");
 const count=()=>{const n=boxes.filter(box=>box.checked).length;if(picked)picked.textContent=n?`Επιλέχθηκαν ${n} από ${boxes.length}.`:"Κανένας επιλεγμένος.";if(all)all.checked=n>0&&n===boxes.length;};
 boxes.forEach(box=>box.addEventListener("change",count));
 all?.addEventListener("change",()=>{boxes.forEach(box=>{if(!box.closest("label").hidden)box.checked=all.checked;});count();});
 form.querySelector("[data-filter-clients]")?.addEventListener("input",event=>{const query=fold(event.target.value.trim());boxes.forEach(box=>{const label=box.closest("label");label.hidden=Boolean(query)&&!fold(label.textContent).includes(query);});});
 // Sent in groups of data-group clients, one after the other, with the count so far: a group that fails stops the rest, and each client sent to is unticked, so sending again reaches only the others.
 // The form is read once, so an edit made while it goes changes no later group; and the send keeps one name until the
 // text changes, so a group sent again after its answer was lost gives nobody a second copy.
 form.addEventListener("input",event=>{if(event.target.name!=="clients"&&!event.target.matches("[data-filter-clients],[data-select-all]"))delete form.dataset.sendKey;});
 form.addEventListener("submit",async event=>{event.preventDefault();const chosen=boxes.filter(box=>box.checked);
  if(!chosen.length){feedback("Διαλέξτε τουλάχιστον έναν πελάτη.",true);return;}
  const size=Number(form.dataset.group)||25,buttons=[...form.querySelectorAll("button")],skipped=[];let sent=0,error="";
  const what=form.querySelector("input[name=kind]:checked")?.value==="message"?"Το μήνυμα":"Η προθεσμία";
  const base=[...new FormData(form)].filter(([name])=>name!=="clients");
  if(!form.dataset.sendKey&&crypto.randomUUID)form.dataset.sendKey=crypto.randomUUID();const named=form.dataset.sendKey;
  // Nothing in it is edited while it goes: the groups carry what was read above.
  const held=[...form.elements].filter(el=>!el.disabled);held.forEach(el=>el.disabled=true);let unsure=false;
  for(let i=0;i<chosen.length;i+=size){const data=new FormData();base.forEach(([name,value])=>data.append(name,value));if(named)data.append("send_key",named);chosen.slice(i,i+size).forEach(box=>data.append("clients",box.value));
   if(picked)picked.textContent=`Αποστολή: ${sent} από ${chosen.length}…`;
   try{const response=await fetch(actionOf(form),{method:"POST",body:data,credentials:"same-origin",cache:"no-store",headers:{"X-CSRFToken":csrf(),"Accept":"application/json"}}).catch(connectionFailure);
    // A refusal in words is a group not sent; any other answer, or none, leaves it unknown.
    const result=await response.json().catch(()=>({}));if(!Array.isArray(result.skipped)){if(result.message)error=result.message;else unsure=true;break;}
    (result.sent_ids||[]).forEach(id=>{const box=boxes.find(b=>b.value===id);if(box)box.checked=false;});sent+=result.sent||0;skipped.push(...result.skipped);
   }catch(_){unsure=true;break;}}
  held.forEach(el=>el.disabled=false);count();
  if(!error&&!unsure&&!skipped.length){const done=`${what} στάλθηκε σε ${sent} ${sent===1?"πελάτη":"πελάτες"}.`;try{sessionStorage.setItem("techmerion-flash",done);}catch(_){}location.assign("/office/send/");return;}
  let message=`${what} στάλθηκε σε ${sent} από ${chosen.length} πελάτες.`;
  // Who it did not reach, and why, in a list under the clients, not in the notice over the page.
  let list=form.querySelector(".send-skipped");if(!list){list=document.createElement("ul");list.className="send-skipped";picked?.after(list);}
  // A client the answer does not name (access changed since the page opened) is named as this page lists it.
  list.replaceChildren(...skipped.map(s=>{const item=document.createElement("li"),listed=s.id&&boxes.find(box=>box.value===s.id)?.closest("label").querySelector("strong")?.textContent.trim();item.textContent=`${listed||s.name}: ${s.reason}`;return item;}));list.hidden=!skipped.length;
  if(skipped.length)message+=` Δεν στάλθηκε σε ${skipped.length}· δείτε τη λίστα κάτω από τους πελάτες.`;
  if(error)message+=` ${error} Όσοι μένουν επιλεγμένοι δεν το έλαβαν· πατήστε ξανά «Αποστολή» για αυτούς.`;
  if(unsure)message+=" Η σύνδεση διακόπηκε πριν έρθει απάντηση: σε όσους μένουν επιλεγμένους μπορεί να έχει ήδη σταλεί. Πατήστε ξανά «Αποστολή»· όποιος το έλαβε δεν θα το λάβει δεύτερη φορά.";
  feedback(message,true);});
 count();});
// «Σήμερα»: the month's three figures count up once. The real text stays in the page; the
// moving number is drawn over it (data-shown, CSS ::after), so readers, copy and tests always get the true figure.
if(matchMedia("(prefers-reduced-motion: no-preference)").matches){const euro=v=>{const [whole,cents]=Math.abs(v).toFixed(2).split(".");return (v<0?"−":"")+whole.replace(/\B(?=(\d{3})+(?!\d))/g,".")+","+cents+" €";};document.querySelectorAll("[data-count]").forEach(cell=>{const shown=cell.textContent.trim();const end=(shown.startsWith("−")?-1:1)*Number(shown.replace(/[^\d,]/g,"").replace(",","."));if(!Number.isFinite(end)||end===0)return;const start=performance.now();cell.dataset.shown=euro(0);cell.classList.add("counting");const step=now=>{const k=Math.min(1,(now-start)/900);if(k<1){cell.dataset.shown=euro(end*(1-Math.pow(1-k,3)));requestAnimationFrame(step);}else{cell.classList.remove("counting");delete cell.dataset.shown;}};requestAnimationFrame(step);});}
// «Όλοι οι πελάτες»: the whole row opens the client; links, buttons, fields, tips, modified clicks and selecting text keep their own behaviour.
document.addEventListener("click",event=>{const row=event.target.closest?.("tr[data-href]");if(!row||event.defaultPrevented||event.button!==0||event.ctrlKey||event.metaKey||event.shiftKey||event.altKey)return;if(event.target.closest("a,button,input,label,select,summary,textarea,.tip"))return;if(String(getSelection()).trim())return;const href=row.dataset.href;if(/^\/(?!\/)/.test(href))location.assign(href);});
// "/" goes to the list's search, unless the person is typing somewhere.
document.addEventListener("keydown",event=>{if(event.key!=="/"||event.ctrlKey||event.metaKey||event.altKey||event.defaultPrevented)return;if(event.target.closest?.("input,textarea,select,[contenteditable]"))return;const search=document.querySelector("input[data-filter]");if(!search)return;event.preventDefault();search.focus();search.select();});
// «Σήμερα» (templates/_calendar.html, _pending.html): a marked day of the calendar, or a line of
// what is needed from the client, opens that day in place of the list, and «Όλα όσα χρειάζονται από εσάς» brings the
// list back. The address keeps the day so the page comes back to it after a form. Without this script the same links
// load the page with that day open.
document.addEventListener("click",event=>{const day=event.target.closest?.("a[data-day],a[data-open-day]");if(!day||event.ctrlKey||event.metaKey||event.shiftKey)return;
 const on=day.dataset.day||day.dataset.openDay,page=day.closest("main"),panels=[...(page?.querySelectorAll("[data-day-panel]")||[])],list=page?.querySelector("[data-day-list]"),panel=panels.find(p=>p.dataset.dayPanel===on);if(!list||(on!=="all"&&!panel))return;event.preventDefault();
 panels.forEach(p=>{p.hidden=p!==panel;});list.hidden=!!panel;page.querySelectorAll("a[data-day]").forEach(d=>{if(d.dataset.day===on)d.setAttribute("aria-current","date");else d.removeAttribute("aria-current");});
 history.replaceState(history.state,"",day.getAttribute("href"));
 const box=(panel||list).closest(".box");
 // Enter can hide the link that had focus. Announce the new heading and keep Tab in the revealed section.
 if(event.detail===0){const heading=panel?panel.querySelector(".cal-date"):box.querySelector("#pending-title");
  if(heading){heading.tabIndex=-1;heading.focus();return;}}
 box.scrollIntoView({block:"nearest"});});
