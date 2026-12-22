// Background browser regression: the actual reader template/module, synthetic PDF actions and the response policy.
// Only loopback fixtures and a disposable browser profile. No installed app profile, credentials or live endpoint.
// npm ci --ignore-scripts && npm run build; npx playwright install chromium; node tools/check_pdf_reader.mjs
import http from 'node:http';
import fs from 'node:fs/promises';
import path from 'node:path';
import {fileURLToPath} from 'node:url';
import {createRequire} from 'node:module';
import assert from 'node:assert/strict';

const root=path.resolve(path.dirname(fileURLToPath(import.meta.url)),'..');
const arg=name=>{const i=process.argv.indexOf(name);return i<0?undefined:process.argv[i+1];};
const dependencies=path.resolve(arg('--module-root')||root);
const {chromium}=createRequire(path.join(dependencies,'package.json'))('playwright');
const vendor=path.join(dependencies,'static/vendor');
const output=arg('--output')||path.join(root,'.runtime/pdf-browser');
await fs.mkdir(output,{recursive:true});
const appCsp="default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data: blob:; font-src 'self'; media-src 'self' blob:; connect-src 'self'; frame-src 'self'; frame-ancestors 'none'; base-uri 'none'; object-src 'none'; form-action 'self'";
const pdfCsp="sandbox; default-src 'none'; script-src 'none'; style-src 'unsafe-inline'; img-src data: blob:; font-src data:; media-src data: blob:; connect-src 'none'; frame-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'self'";
const common={'Cache-Control':'no-store','X-Content-Type-Options':'nosniff',
  'Cross-Origin-Embedder-Policy':'require-corp','Cross-Origin-Resource-Policy':'same-origin'};
const template=await fs.readFile(path.join(root,'templates/reader.html'),'utf8');
const html='<!doctype html><meta charset="utf-8">'+template.split("{% if document.mime == 'application/pdf' %}")[1]
  .split("{% elif 'audio/'")[0].replace('/b/{{ business.id }}/documents/{{ document.id }}/view/','/protected.pdf')
  .replaceAll(/\{%\s*static\s+'([^']+)'\s*%\}/g,'/static/$1');
let pdf,origin;
const hits=[];
const server=http.createServer(async(req,res)=>{
  try {
    let body,type='text/html',csp=appCsp;
    const headers={...common};
    if(req.url.startsWith('/canary')){hits.push(req.url);body='observed';type='text/plain';}
    else if(req.url.endsWith('.pdf')){body=pdf;type='application/pdf';csp=pdfCsp;
      headers['Content-Disposition']=req.url==='/protected.pdf'?'attachment; filename="synthetic.pdf"':'inline';}
    else if(req.url==='/positive'){body='<script src="/positive.js"></script>';}
    else if(req.url==='/positive.js'){body="fetch('/canary?positive'); alert('POSITIVE_CONTROL');";type='text/javascript';}
    else if(req.url==='/static/pdf-reader.js'){body=await fs.readFile(path.join(root,'static/pdf-reader.js'));type='text/javascript';}
    else if(['/static/vendor/pdf.mjs','/static/vendor/pdf.worker.mjs'].includes(req.url)){
      body=await fs.readFile(path.join(vendor,path.basename(req.url)));type='text/javascript';}
    else if(req.url==='/reader'){body=html;}
    else {res.writeHead(404);res.end();return;}
    body=Buffer.isBuffer(body)?body:Buffer.from(body);
    res.writeHead(200,{...headers,'Content-Type':type,'Content-Length':body.length,'Content-Security-Policy':csp});
    res.end(body);
  }catch(error){res.writeHead(500);res.end(String(error));}
});
await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
origin=`http://127.0.0.1:${server.address().port}`;
function syntheticPdf(){
  const literal=value=>'('+value.replaceAll('\\','\\\\').replaceAll('(','\\(').replaceAll(')','\\)')+')';
  const stream=n=>{const body=`BT /F1 18 Tf 72 720 Td (SYNTHETIC PDF PAGE ${n}) Tj ET`;
    return `<< /Length ${body.length} >>\nstream\n${body}\nendstream`;};
  const action=`app.alert('TMO_PDF_ACTION'); try { this.submitForm({cURL:'${origin}/canary?pdf',cSubmitAs:'HTML'}); } catch(e) {} try { fetch('${origin}/canary?dom'); } catch(e) {}`;
  const objects=[
    '<< /Type /Catalog /Pages 2 0 R /OpenAction 8 0 R /Names << /JavaScript << /Names [(synthetic) 8 0 R] >> >> >>',
    '<< /Type /Pages /Kids [4 0 R 6 0 R] /Count 2 >>',
    '<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>',
    '<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Resources << /Font << /F1 3 0 R >> >> /Contents 5 0 R >>',stream(1),
    '<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Resources << /Font << /F1 3 0 R >> >> /Contents 7 0 R >>',stream(2),
    `<< /S /JavaScript /JS ${literal(action)} >>`];
  let data='%PDF-1.7\n';const offsets=[0];
  objects.forEach((object,i)=>{offsets.push(data.length);data+=`${i+1} 0 obj\n${object}\nendobj\n`;});
  const start=data.length;
  data+=`xref\n0 ${offsets.length}\n0000000000 65535 f \n`;
  data+=offsets.slice(1).map(offset=>`${String(offset).padStart(10,'0')} 00000 n \n`).join('');
  return Buffer.from(data+`trailer\n<< /Size ${offsets.length} /Root 1 0 R >>\nstartxref\n${start}\n%%EOF\n`);
}
pdf=syntheticPdf();
let browser;
const results={};
try {
  // Use full Chromium's new headless mode: the smaller headless shell has no built-in PDF viewer control.
  browser=await chromium.launch({headless:true,channel:arg('--browser')?undefined:'chromium',
    executablePath:arg('--browser')});
  results.browser=browser.version();
  const context=await browser.newContext({acceptDownloads:true,serviceWorkers:'block'});
  await context.route('**/*',route=>{
    const url=route.request().url();
    return url.startsWith(origin+'/')||url.startsWith('chrome://')||url.startsWith('chrome-extension://')?
      route.continue():route.abort();
  });
  const dialogs=[],errors=[];
  context.on('page',page=>{page.on('dialog',async dialog=>{dialogs.push(dialog.message());await dialog.dismiss();});
    page.on('pageerror',error=>errors.push(String(error)));});
  const page=await context.newPage();
  await page.goto(origin+'/positive');await page.waitForTimeout(500);
  assert.deepEqual(dialogs,['POSITIVE_CONTROL']);assert.deepEqual(hits,['/canary?positive']);
  dialogs.length=hits.length=0;
  await page.goto(origin+'/reader');
  await page.waitForFunction(()=>document.querySelector('#pdf-page').textContent==='1 / 2');
  assert.match(await page.locator('#pdf-text').innerText(),/SYNTHETIC PDF PAGE 1/);
  await page.locator('#pdf-next').click();
  await page.waitForFunction(()=>document.querySelector('#pdf-page').textContent==='2 / 2');
  assert.match(await page.locator('#pdf-text').innerText(),/SYNTHETIC PDF PAGE 2/);
  await page.locator('#pdf-prev').click();
  await page.waitForFunction(()=>document.querySelector('#pdf-page').textContent==='1 / 2');
  const actions=await page.evaluate(async()=>{const lib=await import('/static/vendor/pdf.mjs');
    const doc=await lib.getDocument({url:'/protected.pdf',isEvalSupported:false}).promise;
    const found=await doc.getJSActions();return found instanceof Map?Object.fromEntries(found):found;});
  assert.match(JSON.stringify(actions),/TMO_PDF_ACTION/);
  assert.deepEqual(dialogs,[]);assert.deepEqual(hits,[]);assert.deepEqual(errors,[]);
  await page.screenshot({path:path.join(output,'reader.png'),fullPage:true});
  results.reader='PASS: two pages, previous/next, text and PDF actions present but not executed';
  const raw=await context.newPage();
  await raw.goto(origin+'/inline-control.pdf');
  for(let n=0;n<50&&!dialogs.includes('TMO_PDF_ACTION');n++)await raw.waitForTimeout(100);
  assert.ok(dialogs.includes('TMO_PDF_ACTION'),'positive control must execute the inline PDF action despite CSP');
  results.inline_control={dialogs:[...dialogs],canaryRequests:[...hits]};
  await raw.screenshot({path:path.join(output,'inline-control.png')});await raw.close();
  dialogs.length=hits.length=0;
  const downloadPage=await context.newPage();
  const received=downloadPage.waitForEvent('download');
  await downloadPage.goto(origin+'/protected.pdf').catch(error=>assert.match(String(error),/ERR_ABORTED|Download is starting/));
  const download=await received;
  assert.deepEqual(await fs.readFile(await download.path()),pdf);
  await downloadPage.waitForTimeout(500);
  assert.deepEqual(dialogs,[]);assert.deepEqual(hits,[]);
  results.fixed='PASS: direct navigation downloads identical bytes; no PDF viewer or action executes';
  console.log(JSON.stringify(results,null,2));
} finally {
  await browser?.close();server.closeAllConnections();await new Promise(resolve=>server.close(resolve));
  await fs.writeFile(path.join(output,'result.json'),JSON.stringify(results,null,2));
}
