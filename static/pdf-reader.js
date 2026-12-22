const root=document.querySelector("#pdf-reader");
if(root){try{const pdfjs=await import(root.dataset.pdfjs||"/static/vendor/pdf.mjs");pdfjs.GlobalWorkerOptions.workerSrc=root.dataset.worker||"/static/vendor/pdf.worker.mjs";const doc=await pdfjs.getDocument({url:root.dataset.source,isEvalSupported:false,withCredentials:true}).promise;let current=1,shown=0,drawing=false;
 // One page is drawn at a time, off the page, and its picture, number and text are put on the page together. Two
 // quick presses of «Επόμενη» started two drawings on one canvas, and page 2 stayed under «3 / 3». A press while a page is drawn only moves the number wanted: the page wanted last is drawn next,
 // and a failed intermediate render does not discard a newer navigation request.
 const draw=async number=>{const page=await doc.getPage(number),view=page.getViewport({scale:1.3}),sheet=document.createElement("canvas");sheet.width=view.width;sheet.height=view.height;await page.render({canvas:sheet,viewport:view}).promise;const text=await page.getTextContent();return {sheet,text:text.items.map(x=>x.str).join(" ")};};
 const show=async()=>{if(drawing)return;drawing=true;try{while(shown!==current){const wanted=current;let page;
   try{page=await draw(wanted);}catch(error){if(wanted!==current)continue;current=shown||current;throw error;}
   if(wanted!==current)continue;
   const canvas=document.querySelector("#pdf-canvas");canvas.width=page.sheet.width;canvas.height=page.sheet.height;canvas.getContext("2d").drawImage(page.sheet,0,0);
   document.querySelector("#pdf-page").textContent=`${wanted} / ${doc.numPages}`;document.querySelector("#pdf-text").textContent=page.text;shown=wanted;}}
  finally{drawing=false;}};
 const turn=step=>{const next=current+step;if(next<1||next>doc.numPages)return;current=next;show().catch(()=>{});};
 document.querySelector("#pdf-prev").onclick=()=>turn(-1);document.querySelector("#pdf-next").onclick=()=>turn(1);await show();
 }catch(_){const message=document.createElement("p");message.textContent="Η προεπισκόπηση δεν είναι διαθέσιμη. Κατεβάστε το πρωτότυπο από τον παραπάνω σύνδεσμο.";root.append(message);}}
