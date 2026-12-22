import {mkdir,copyFile} from 'node:fs/promises';
await mkdir('static/vendor',{recursive:true});
await copyFile('node_modules/pdfjs-dist/build/pdf.mjs','static/vendor/pdf.mjs');await copyFile('node_modules/pdfjs-dist/build/pdf.worker.mjs','static/vendor/pdf.worker.mjs');
// Keep licenses with vendored assets; no runtime CDN or tracking.
await copyFile('node_modules/pdfjs-dist/LICENSE','static/vendor/PDFJS-LICENSE');
