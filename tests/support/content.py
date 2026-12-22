"""What the tests put into a business: stored files, published reports, Office and PDF files built here, the office's
publication pipeline, and the DGX worker's side of a job, run through the real worker code against the app.
Synthetic data only."""

import hashlib
import io
import json
import re
import uuid
import wave
import zipfile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.utils import timezone
from core.runtime import encrypt_text
from core.tenancy import tenant_context
from apps.documents.models import Document
from apps.documents.storage import stage_bytes
from apps.publishing.models import Deliverable, Submission, Version
from .world import random_ip, service_key, worker_headers

DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def stored(business, name="note.txt", raw=b"synthetic text", scan_state="clean", text=None, **fields):
    """A document whose encrypted object is in storage, as an upload leaves it, already scanned unless told."""
    staged = stage_bytes(raw, name, business.id)
    with tenant_context(business.id):
        doc = Document(
            id=staged.document_id,
            name=staged.name,
            mime=staged.mime,
            sha256=staged.sha256,
            size=staged.size,
            storage_key=staged.storage_key,
            scan_state=scan_state,
            **fields,
        )
        if text is not None:
            doc.text_enc = encrypt_text(text, "document-text", business.id, doc.id)
        doc.save(force_insert=True)
        return Document.objects.get(id=doc.id)


def wav():
    """A tenth of a second of silence, as a narration's bytes."""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as audio:
        (
            audio.setnchannels(1),
            audio.setsampwidth(2),
            audio.setframerate(8000),
            audio.writeframes(b"\0\0" * 800),
        )
    return buffer.getvalue()


def report(
    business,
    title="SYNTHETIC monthly report",
    period="2026-09",
    right="reports",
    text=None,
    raw=None,
    name=None,
    deliverable=None,
    number=1,
    status="published",
    summary="",
    publisher=None,
):
    """A published report (Version) and its file, as publish() leaves them."""
    text = text if text is not None else f"AFM {business.afm} period {period} synthetic report"
    doc = stored(
        business,
        name or f"report-{period}-{uuid.uuid4().hex[:6]}.txt",
        raw or text.encode(),
        text=text,
        published=True,
        source="staff",
        right=right,
        period=period,
        kind="report",
    )
    with tenant_context(business.id):
        deliverable = deliverable or Deliverable.objects.create(
            title=title, right=right, category="report", source_ref="synthetic-" + uuid.uuid4().hex
        )
        version = Version(
            deliverable=deliverable,
            document=doc,
            number=number,
            period=period,
            status=status,
            title=title,
            published_at=timezone.now(),
            publisher=publisher,
        )
        version.summary_enc = encrypt_text(summary, "version-summary", business.id, version.id)
        version.save()
        return Version.objects.select_related("deliverable", "document").get(id=version.id)


# Office files ----------------------------------------------------------------------------------------------------

W = (
    'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
    'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
    'xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"'
)
RELS = "http://schemas.openxmlformats.org/package/2006/relationships"
OFFICE_RELS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


def word_type(kind):
    return f"application/vnd.openxmlformats-officedocument.wordprocessingml.{kind}+xml"


def docx(body, parts=None, rels="", types=None):
    """A minimal Word file: `body` is the XML inside <w:body>, `parts` more {name: bytes}, `rels` the document's
    relationships. Each added part is declared with the content type Word gives a part of its name (header1.xml a
    header); `types` {name: content type} declares others."""
    declared = {"word/document.xml": word_type("document.main")}
    for name in parts or {}:
        kind = re.sub(r"\d*\.xml$", "", name.rsplit("/", 1)[-1])
        if name.startswith("word/") and kind in {
            "header",
            "footer",
            "footnotes",
            "endnotes",
            "comments",
            "numbering",
            "settings",
            "styles",
        }:
            declared[name] = word_type(kind)
    declared.update(types or {})
    files = {
        "[Content_Types].xml": '<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/'
        'package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.'
        'relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Default Extension="htm" '
        'ContentType="text/html"/>'
        + "".join(f'<Override PartName="/{name}" ContentType="{kind}"/>' for name, kind in declared.items())
        + "</Types>",
        "_rels/.rels": f'<Relationships xmlns="{RELS}"><Relationship Id="rId1" Type="{OFFICE_RELS}/officeDocument" '
        'Target="word/document.xml"/></Relationships>',
        "word/document.xml": f"<w:document {W}><w:body>{body}</w:body></w:document>",
        "word/_rels/document.xml.rels": f'<Relationships xmlns="{RELS}">{rels}</Relationships>',
        **(parts or {}),
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, value in files.items():
            archive.writestr(name, value.encode() if isinstance(value, str) else value)
    return buffer.getvalue()


def paragraph(text):
    return f"<w:p><w:r><w:t>{text}</w:t></w:r></w:p>"


def xlsx(build, patch=None, parts=None):
    """A workbook made by openpyxl: `build(workbook)` fills it, then the saved package is edited for what openpyxl
    does not write: `patch` {part: function(xml text) -> xml text} changes parts (a cached formula result, for
    example), `parts` {name: text} adds new ones."""
    from openpyxl import Workbook

    book = Workbook()
    build(book)
    buffer = io.BytesIO()
    book.save(buffer)
    raw = buffer.getvalue()
    if not patch and not parts:
        return raw
    source = zipfile.ZipFile(io.BytesIO(raw))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        for item in source.infolist():
            data = source.read(item.filename)
            if item.filename in (patch or {}):
                data = patch[item.filename](data.decode()).encode()
            archive.writestr(item.filename, data)
        for name, text in (parts or {}).items():
            archive.writestr(name, text.encode())
    return out.getvalue()


def pdf(text_pages=("AFM 094000001 period 2026-09",), root=None, edit=None):
    """A PDF with one text line per page. `root` adds entries to its catalogue ({"/Name": pdf object}); `edit(writer)`
    changes anything else before it is written."""
    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    writer = PdfWriter()
    font = writer._add_object(
        DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            }
        )
    )
    for text in text_pages:
        page = writer.add_blank_page(width=595, height=842)
        stream = DecodedStreamObject()
        stream.set_data(f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode("latin-1"))
        page[NameObject("/Contents")] = writer._add_object(stream)
        page[NameObject("/Resources")] = DictionaryObject(
            {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})}
        )
    for key, value in (root or {}).items():
        writer._root_object[NameObject(key)] = value
    if edit:
        edit(writer)
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def pictured_pdf(shade=0x80, pixels=None, size=(4, 4)):
    """A receipt printed as a picture (an ΑΠΔ through «Microsoft Print to PDF»): one page, an image, no words, or the
    gray `pixels` of a page of this `size` that has some."""
    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject, NumberObject

    writer = PdfWriter()
    page = writer.add_blank_page(width=595, height=842)
    image = DecodedStreamObject()
    image.set_data(pixels or bytes([shade]) * 16)
    image.update(
        {
            NameObject("/Type"): NameObject("/XObject"),
            NameObject("/Subtype"): NameObject("/Image"),
            NameObject("/Width"): NumberObject(size[0]),
            NameObject("/Height"): NumberObject(size[1]),
            NameObject("/ColorSpace"): NameObject("/DeviceGray"),
            NameObject("/BitsPerComponent"): NumberObject(8),
        }
    )
    content = DecodedStreamObject()
    content.set_data(b"q 500 0 0 700 50 70 cm /Im0 Do Q")
    page[NameObject("/Contents")] = writer._add_object(content)
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/XObject"): DictionaryObject({NameObject("/Im0"): writer._add_object(image)})}
    )
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


# The DGX worker, run for real against the app --------------------------------------------------------------------


class Reply:
    """What the worker reads from an httpx response."""

    def __init__(self, response):
        self.status_code = response.status_code
        self.content = response.content
        self.headers = _Headers({k.lower(): v for k, v in response.items()})

    def json(self):
        return json.loads(self.content)

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"hub answered {self.status_code}: {self.content[:200]!r}")


class _Headers(dict):
    def get(self, key, default=None):
        return super().get(key.lower(), default)


class Hub:
    """Stands in for the worker's httpx.Client: its requests reach the app through Django's test client, from the
    private network, with the worker's bearer token."""

    def __init__(self, token, ip="127.0.0.1"):
        self.client = Client(REMOTE_ADDR=ip)
        self.auth = worker_headers(token)
        self.sent = []
        self.refused = []  # (method, path, status, body) of every answer of 400 or more
        self.found = None  # what work_once returned

    def _kept(self, method, path, response):
        self.sent.append((method, path))
        if response.status_code >= 400:
            self.refused.append((method, path, response.status_code, response.content[:300]))
        return Reply(response)

    def get(self, path, headers=None):
        return self._kept("GET", path, self.client.get(path, headers={**self.auth, **(headers or {})}))

    def post(self, path, json=None, data=None, files=None, headers=None):  # noqa: A002 - httpx's own names
        if files:
            fields = dict(data or {})
            for field, (name, handle, mime) in files.items():
                fields[field] = SimpleUploadedFile(name, handle.read(), content_type=mime)
            return self._kept(
                "POST", path, self.client.post(path, fields, headers={**self.auth, **(headers or {})})
            )
        return self._kept(
            "POST",
            path,
            self.client.post(
                path,
                _dumps(json or {}),
                content_type="application/json",
                headers={**self.auth, **(headers or {})},
            ),
        )


def _dumps(value):
    return json.dumps(value, ensure_ascii=False, default=str)


class Model:
    """Stands in for the language model behind dgx.worker.llm: answers each contract in a fixed way and keeps what it
    was given. Keyword arguments override an answer, keyed by the contract's first field ("afm", "consistent",
    "text", "title", "approved"): a dict, or a function of the data given."""

    def __init__(self, **answers):
        self.calls = []
        self.failures = []  # what the worker raised while processing (work_once itself only prints a line)
        self.answers = answers

    def __call__(self, data, contract, lost=None):
        self.calls.append((data, contract))
        key = re.match(r'\{"(\w+)"', contract).group(1)
        if key in self.answers:
            answer = self.answers[key]
            return dict(answer(data) if callable(answer) else answer)
        if key == "afm":  # the publication check reads the AFM and period back from the text
            text, name = data["document_text"], data.get("file_name", "")
            found = re.search(r"AFM\s*(\d{9})", text) or re.search(r"(?<!\d)(\d{9})(?!\d)", name)
            period = re.search(r"20\d{2}-(?:0[1-9]|1[0-2]|Q[1-4])", f"{name} {text}")
            return {
                "afm": found.group(1) if found else "",
                "period": period.group(0) if period else "",
                "evidence": text[:80],
                "conflicts": [],
            }
        if key == "consistent":
            return {"consistent": True, "reason": "synthetic"}
        if key == "text":
            return {
                "text": "Συνθετικό προσχέδιο απάντησης.",
                "sources": [],
                "topic": "unknown",
                "requires_accountant": True,
            }
        if key == "title":
            return {"title": "Συνθετικός τίτλος", "kind": "invoice", "period": "unknown", "afm": "unknown"}
        if key == "approved":
            return {"approved": True, "relevant": True, "reason": "synthetic"}
        raise AssertionError("unexpected contract " + contract)


def run_worker(token, business, kinds, model, monkeypatch):
    """One pass of dgx.worker.work_once for one business, with `model` as the language model. Returns the Hub: what
    the worker sent, what the app refused, and whether a job was found; what processing raised is in model.failures."""
    import dgx.worker as worker

    monkeypatch.setattr(worker, "llm", model)
    process = getattr(worker.process, "real", worker.process)

    def recorded(*args):
        try:
            return process(*args)
        except Exception as error:
            model.failures.append(error)
            raise

    recorded.real = process
    monkeypatch.setattr(worker, "process", recorded)
    hub = Hub(token)
    hub.found = worker.work_once(hub, str(business.id), list(kinds))
    return hub


class Office:
    """The office's automation for business A: a report sent through the import API, scanned by the file worker
    (scan_document, run by the conftest's job queue) and checked by the DGX worker, each for real. `auto`: the
    credential may publish on its own once both checks pass (publish:auto)."""

    def __init__(self, cast, jobs, monkeypatch, auto=False):
        self.cast, self.jobs, self.monkeypatch = cast, jobs, monkeypatch
        self.token = service_key(
            [cast.A.id], ["publish:write", "publish:auto"] if auto else ["publish:write"]
        )[1]

    def send(self, raw, name="report-2026-09.txt", expect=201, **metadata):
        meta = {
            "title": "SYNTHETIC monthly report",
            "source_ref": "synthetic-" + uuid.uuid4().hex[:12],
            "period": "2026-09",
            "afm": self.cast.A.afm,
            "sha256": hashlib.sha256(raw).hexdigest(),
            "idempotency_key": uuid.uuid4().hex,
            **metadata,
        }
        response = Client(REMOTE_ADDR=random_ip()).post(
            f"/b/{self.cast.A.id}/api/import/",
            {"file": SimpleUploadedFile(name, raw), "metadata": json.dumps(meta, ensure_ascii=False)},
            headers=worker_headers(self.token),
        )
        assert response.status_code == expect, response.content
        return response.json()["id"]

    def scan(self):
        return self.jobs.run()

    def check(self, model=None):
        return run_worker(
            self.cast.worker_token, self.cast.A, ["publication_check"], model or Model(), self.monkeypatch
        )

    def through(self, raw, name="report-2026-09.txt", model=None, **metadata):
        """Sent, scanned and checked: the submission as the pipeline left it."""
        submission_id = self.send(raw, name, **metadata)
        self.scan()
        self.check(model)
        return self.submission(submission_id)

    def submission(self, submission_id):
        with tenant_context(self.cast.A.id):
            return Submission.objects.select_related("document", "deliverable", "version").get(
                id=submission_id
            )
