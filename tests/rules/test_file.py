"""FILE-01..07: what a file must pass before anyone sees it, and before the office's report reaches a client.

Each rule is checked where it is enforced (the validators and parsers) and end to end: a client's upload through the
documents page, the office's report through the import API, the file worker (scan_document) and the DGX worker
(dgx/worker.py), run for real against the app with a stand-in model.

Business A's own report says GOOD; FOREIGN is business B's tax number, which must never pass unseen in A's report."""

import hashlib
import io
import logging
import os
import re
import warnings
import zipfile
from contextlib import contextmanager
import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from pypdf.constants import UserAccessPermissions
from pypdf.generic import (
    ArrayObject,
    DecodedStreamObject,
    DictionaryObject,
    FloatObject,
    NameObject,
    TextStringObject,
)
from core.errors import DomainError
from core.tenancy import tenant_context
from core.validation import check_publication, envelope_digest, html_review_reasons, publication_envelope
from apps.ai_jobs.models import AIJob
from apps.businesses.models import OfficeAlert
from apps.documents.models import Document
from apps.notifications.models import Notification
from apps.numbers.models import Dataset
from apps.publishing.extraction import AI_TEXT_LIMIT, extract_text, pdf_review_reasons
from apps.publishing.models import Version
from tests.conftest import MALWARE_MARKER
from tests.support.acts import page as screen, post, send
from tests.support.ceremony import JSON
from tests.support.content import (
    DOCX,
    XLSX,
    OFFICE_RELS,
    W,
    Model,
    Office,
    docx,
    paragraph,
    pdf,
    stored,
    word_type,
    xlsx,
)
from tests.support.defects import given
from apps.documents.clamav import Scanner as RealScanner  # collected before conftest stands it in

GOOD = "AFM 094000001 period 2026-09"
FOREIGN = "AFM 094000002"
PDF = "application/pdf"
HTML = "text/html"
MANUAL = {
    "embedded_object_requires_manual_review",
    "pdf_requires_manual_review",
    "workbook_requires_manual_review",
    "format_requires_manual_review",
    "missing_or_oversized_extracted_text",
}


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def findings(raw, name, mime):
    """What the scripted check finds in a file of business A, or why extraction sent it to a person."""
    try:
        text = extract_text(raw, mime)
    except DomainError as error:
        return {error.code}
    return set(check_publication(raw, name, text, "094000001", "2026-09", sha(raw)).errors)


def stopped(raw, name, mime):
    """The file cannot publish unseen: the check names the other tax number, or a person must look at it."""
    found = findings(raw, name, mime)
    return "afm_mismatch" in found or bool(found & MANUAL)


def rows(business, model, **filters):
    with tenant_context(business.id):
        return list(model.objects.filter(**filters))


# Files built for the checks --------------------------------------------------------------------------------------


def word(body="", parts=None, rels="", types=None):
    return docx(paragraph(GOOD) + body, parts, rels, types)


def word_part(root, inner=None):
    return f"<w:{root} {W}>{inner or paragraph(FOREIGN)}</w:{root}>"


def sheet(fill=None, patch=None, parts=None):
    def build(book):
        book.active["A1"] = GOOD
        if fill:
            fill(book, book.active)

    return xlsx(build, patch, parts)


def annotation(subtype, **entries):
    item = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Annot"),
            NameObject("/Subtype"): NameObject(subtype),
            NameObject("/Rect"): ArrayObject([FloatObject(v) for v in (72, 72, 144, 144)]),
        }
    )
    for key, value in entries.items():
        item[NameObject("/" + key)] = value
    return item


def annotated(item):
    return pdf(edit=lambda writer: writer.add_annotation(page_number=0, annotation=item))


def with_field(value):
    def edit(writer):
        field = DictionaryObject(
            {
                NameObject("/FT"): NameObject("/Tx"),
                NameObject("/T"): TextStringObject("synthetic"),
                NameObject("/V"): TextStringObject(value),
            }
        )
        writer._root_object[NameObject("/AcroForm")] = DictionaryObject(
            {NameObject("/Fields"): ArrayObject([writer._add_object(field)])}
        )

    return pdf(edit=edit)


def with_xmp(value):
    def edit(writer):
        stream = DecodedStreamObject()
        stream.set_data(
            (
                '<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-'
                'syntax-ns#"><rdf:Description xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>'
                f"{value}</dc:title></rdf:Description></rdf:RDF></x:xmpmeta>"
            ).encode()
        )
        stream[NameObject("/Type")] = NameObject("/Metadata")
        stream[NameObject("/Subtype")] = NameObject("/XML")
        writer._root_object[NameObject("/Metadata")] = writer._add_object(stream)

    return pdf(edit=edit)


def html(body):
    return f"<!doctype html><html><body><p>{GOOD}</p>{body}</body></html>".encode()


def comment(book, ws):
    from openpyxl.comments import Comment

    ws["B2"].comment = Comment(FOREIGN, "SYNTHETIC")


def number_format(book, ws):
    ws["B3"] = 5
    ws["B3"].number_format = f'"{FOREIGN}" 0.00'


def validation(**options):
    def fill(book, ws):
        from openpyxl.worksheet.datavalidation import DataValidation

        rule = DataValidation(**options)
        ws.add_data_validation(rule)
        rule.add("C1")

    return fill


def tooltip(book, ws):
    ws["D1"] = "Δείτε"
    ws["D1"].hyperlink = "https://example.test/synthetic"
    ws["D1"].hyperlink.tooltip = FOREIGN


def cached(xml):
    """Formula cell A2 (=A1) with a stale cached result: what Excel shows until it recalculates."""
    return re.sub(
        r'<c r="A2"[^>]*>.*?</c>',
        f'<c r="A2" t="str"><f>A1</f><v>{FOREIGN} SYNTHETIC payroll</v></c>',
        xml,
        flags=re.S,
    )


def formula(book, ws):
    ws["A2"] = "=A1"


XDR = (
    'xmlns:xdr="http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing" '
    'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"'
)
PICTURE_DESCRIPTION = (
    f"<xdr:wsDr {XDR}><xdr:oneCellAnchor><xdr:from><xdr:col>4</xdr:col><xdr:colOff>0</xdr:colOff>"
    '<xdr:row>4</xdr:row><xdr:rowOff>0</xdr:rowOff></xdr:from><xdr:ext cx="1" cy="1"/><xdr:sp>'
    f'<xdr:nvSpPr><xdr:cNvPr id="2" name="Picture 1" descr="{FOREIGN}"/><xdr:cNvSpPr/></xdr:nvSpPr>'
    "<xdr:spPr/></xdr:sp><xdr:clientData/></xdr:oneCellAnchor></xdr:wsDr>"
)


CLEAN = {
    "text": ("report-2026-09.txt", "text/plain", f"{GOOD}\nSYNTHETIC monthly report".encode()),
    "html": ("report-2026-09.html", HTML, html("")),
    "word": ("report-2026-09.docx", DOCX, word()),
    "excel": ("report-2026-09.xlsx", XLSX, sheet()),
    "pdf": ("report-2026-09.pdf", PDF, pdf()),
}


@pytest.mark.parametrize("kind", CLEAN)
def test_a_clean_report_of_each_kind_passes_the_scripted_check(kind):
    name, mime, raw = CLEAN[kind]
    assert findings(raw, name, mime) == set()


# Payroll and tax documents as the office receives them ------------------------

WRITTEN = {
    "ΑΠΔ receipt": "Α.Φ.Μ. 094000001\nΠερίοδος Από 9/2026\nΠερίοδος Έως 9/2026",
    "ΦΜΥ payment note": "Α.Φ.Μ. 094000001\nΗμερολογιακή Περίοδος 01/09/2026-30/09/2026\nΗμ/νία Έκδοσης 20/10/2026",
    "payroll receipt": "Α.Φ.Μ. : Ημερομηνία Πληρωμής :\n094000001\nΕΞΟΦΛΗΤΙΚΗ ΑΠΟΔΕΙΞΗ ΜΙΣΘΟΔΟΣΙΑΣ - ΣΕΠΤΕΜΒΡΙΟΣ 2026",
    "lower case and genitive": "α.φ.μ.: 094000001 · μισθοδοσία Σεπτεμβρίου 2026",
}


@pytest.mark.parametrize("kind", WRITTEN)
def test_a_greek_document_names_its_client_and_month_as_it_is_written(kind):
    assert findings(WRITTEN[kind].encode(), "ΜΙΣΘΟΔΟΣΙΑ ΠΕΛΑΤΗ.txt", "text/plain") == set()


@pytest.mark.parametrize(
    "text, name, found",
    [
        ("Α.Φ.Μ. 094000001\nΑ.Φ.Μ. 094000002\n9/2026", "ΑΠΔ.txt", "afm_mismatch"),
        ("Α.Φ.Μ. 094000001\nΗμ/νία Έκδοσης 12/09/2026", "ΦΜΥ.txt", "period_missing"),
        ("Α.Φ.Μ. 094000001\n01/09/2026-15/10/2026", "ΦΜΥ.txt", "period_missing"),
        ("Α.Φ.Μ. 094000001\nΑΥΓΟΥΣΤΟΣ 2026", "ΜΙΣΘΟΔΟΣΙΑ.txt", "period_missing"),
        ("Α.Φ.Μ. 094000001\nΣΕΠΤΕΜΒΡΙΟΣ 2026", "ΜΙΣΘΟΔΟΣΙΑ ΑΥΓΟΥΣΤΟΣ 2026.txt", "period_mismatch"),
    ],
)
def test_another_clients_number_another_month_or_a_lone_date_still_stops_it(text, name, found):
    assert found in findings(text.encode(), name, "text/plain")


# FILE-01: intake refuses what is not what it claims, before anything is stored ----------------------------------


def zipped(entries, encrypted=False):
    """`entries` {name: data}, or [(name, data)] for a name given twice."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive, warnings.catch_warnings():
        warnings.simplefilter("ignore")  # zipfile warns of a name written twice: that is the point
        for name, data in entries.items() if isinstance(entries, dict) else entries:
            archive.writestr(name, data)
    raw = bytearray(buffer.getvalue())
    if encrypted:  # zipfile clears the flag when it writes: set bit 0 in every local and central header
        for signature, offset in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):
            for match in re.finditer(re.escape(signature), raw):
                raw[match.start() + offset] |= 1
    return bytes(raw)


DOCUMENT_XML = f"<w:document {W}><w:body>{paragraph(GOOD)}</w:body></w:document>"
REFUSED = {
    "a program": ("tool.exe", b"MZ\x90\x00synthetic", "file_type_or_size"),
    "a name without a type": ("report", b"synthetic", "file_type_or_size"),
    "an empty file": ("empty.txt", b"", "file_type_or_size"),
    "a program named pdf": ("report.pdf", b"MZ\x90\x00synthetic", "file_signature_mismatch"),
    "a jpeg named png": ("photo.png", b"\xff\xd8\xff\xe0synthetic", "file_signature_mismatch"),
    "text in another encoding": ("notes.txt", "Δοκιμή".encode("cp1253"), "utf8_required"),
    "text with a NUL byte": ("notes.txt", b"synthetic\x00text", "binary_in_text"),
    "a member above its folder": (
        "report.docx",
        zipped({"word/document.xml": DOCUMENT_XML, "../evil.xml": "<x/>"}),
        "unsafe_path",
    ),
    "a member with a drive": (
        "report.docx",
        zipped({"word/document.xml": DOCUMENT_XML, "C:/evil.xml": "<x/>"}),
        "unsafe_path",
    ),
    "a member with an absolute path": (
        "report.docx",
        zipped({"word/document.xml": DOCUMENT_XML, "/evil.xml": "<x/>"}),
        "unsafe_path",
    ),
    "a word file without its document": (
        "report.docx",
        zipped({"xl/workbook.xml": "<workbook/>"}),
        "office_container_mismatch",
    ),
    "a word file named xlsx": ("report.xlsx", word(), "office_container_mismatch"),
    "too many members": (
        "report.docx",
        zipped({"word/document.xml": DOCUMENT_XML, **{f"word/media/{i}.xml": "<x/>" for i in range(1500)}}),
        "archive_limits",
    ),
    "a member that inflates a hundredfold": (
        "report.docx",
        zipped({"word/document.xml": DOCUMENT_XML, "word/fill.xml": b"0" * 400_000}),
        "archive_limits",
    ),
    "an encrypted member": (
        "report.docx",
        zipped({"word/document.xml": DOCUMENT_XML}, encrypted=True),
        "archive_limits",
    ),
    # The integrity check read the last of the same name once for each, past the sizes counted.
    "a member name twice": (
        "report.docx",
        zipped(
            [
                ("word/document.xml", DOCUMENT_XML),
                ("word/fill.xml", "<x/>"),
                ("word/fill.xml", "<x>" + "0" * 4000 + "</x>"),
            ]
        ),
        "archive_limits",
    ),
}


def upload(cast, name, raw, who="owner_a"):
    client = cast.client(who)
    client.raise_request_exception = False  # a crash is an answer too: the test reads its status
    return client.post(
        cast.page(cast.A, "documents/upload/"), {"file": SimpleUploadedFile(name, raw)}, headers=JSON
    )


def stored_objects(tmp_path):
    return [p for p in (tmp_path / "ciphertext").rglob("*") if p.is_file()]


@pytest.mark.parametrize("case", REFUSED)
def test_an_upload_that_is_not_what_it_claims_is_refused_before_storage(cast, tmp_path, case):
    name, raw, code = REFUSED[case]
    response = upload(cast, name, raw)
    assert (response.status_code, response.json()["error"]) == (400, code)
    assert stored_objects(tmp_path) == []
    assert rows(cast.A, Document) == []


def damaged_member():
    """A Word file that opens, whose document part fails its checksum: only the integrity check refuses it."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_STORED) as archive:
        archive.writestr("word/document.xml", DOCUMENT_XML)
    raw = buffer.getvalue()
    return raw.replace(GOOD.encode(), GOOD.encode()[::-1], 1)


@pytest.mark.parametrize("raw", [b"PK\x03\x04" + b"\x00" * 64, damaged_member()], ids=["header", "member"])
def test_a_corrupt_office_file_is_refused_like_any_other(cast, tmp_path, raw):
    # The header case never reached the member check; a damaged member does.
    response = upload(cast, "report.docx", raw)
    given(stored_objects(tmp_path) == [] and rows(cast.A, Document) == [], "nothing is stored either way")
    assert response.status_code == 400, response.status_code


def test_an_accepted_upload_is_stored_encrypted_and_waits_for_the_scan(cast, tmp_path, jobs):
    raw = f"{GOOD} SYNTHETIC-PLAINTEXT-MARK".encode()
    response = upload(cast, "invoice-2026-09.txt", raw)
    assert response.status_code == 201, response.content
    assert response.json()["state"] == "quarantined"
    [kept] = stored_objects(tmp_path)
    assert b"SYNTHETIC-PLAINTEXT-MARK" not in kept.read_bytes()
    assert jobs.names() == ["scan_document"]


def test_the_uploads_scan_and_the_sweeps_second_offer_share_one_lock(cast, jobs):
    """Two scans of one file never run at once only if the upload's scan
    and the sweep's offer of a stalled one are queued under the same lock."""
    import io
    from datetime import timedelta
    from django.core.management import call_command
    from django.utils import timezone

    response = upload(cast, "invoice-2026-09.txt", f"{GOOD} SYNTHETIC lock".encode())
    assert response.status_code == 201, response.content
    [(_task, first, kwargs)] = jobs.waiting
    jobs.waiting.clear()
    with tenant_context(cast.A.id):
        Document.objects.filter(id=kwargs["document_id"]).update(
            updated_at=timezone.now() - timedelta(minutes=10)
        )
    call_command("sweep", business=[str(cast.A.id)], stdout=io.StringIO(), stderr=io.StringIO())
    again = [lock for task, lock, kw in jobs.waiting if kw.get("document_id") == kwargs["document_id"]]
    assert first == f"scan:{kwargs['document_id']}" and again == [first], (first, again)


def test_files_sent_again_after_a_lost_answer_are_the_same_files(cast, jobs):
    """«Αποστολή» pressed again after the answer was lost (a phone on a weak signal) stored and announced every
    file twice. The page names one sending; the same files sent again under its name are the files already received,
    and other files under that name are refused."""
    from apps.messaging.models import Message

    def sent(raws, reference):
        files = [SimpleUploadedFile(f"invoice-{n}-2026-09.txt", raw) for n, raw in enumerate(raws, 1)]
        return cast.client("owner_a").post(
            cast.page(cast.A, "documents/upload/"),
            {"file": files, "client_reference": reference},
            headers=JSON,
        )

    pages = [screen(cast, "owner_a", "documents/?from=you").content.decode() for _ in range(2)]
    codes = [re.search(r'name="client_reference" value="([0-9a-f-]{36})"', page).group(1) for page in pages]
    assert "data-once" in pages[0] and codes[0] != codes[1]  # each page its own code
    raws = [f"{GOOD} SYNTHETIC invoice one".encode(), f"{GOOD} SYNTHETIC invoice two".encode()]
    first = sent(raws, "synthetic-sending-1")
    assert first.status_code == 201, first.content
    again = sent(raws, "synthetic-sending-1")
    assert again.status_code == 201 and again.json()["ids"] == first.json()["ids"]
    assert len(rows(cast.A, Document)) == 2 and len(rows(cast.A, Message, sender=cast.owner_a)) == 2
    assert jobs.names() == ["scan_document"] * 2
    other = sent([raws[0], f"{GOOD} SYNTHETIC another invoice".encode()], "synthetic-sending-1")
    assert (other.status_code, other.json()["error"]) == (409, "message_idempotency_conflict")
    assert "Ανανεώστε τη σελίδα" in other.json()["message"]
    assert len(rows(cast.A, Document)) == 2
    assert sent(raws, "synthetic-sending-2").status_code == 201  # chosen again on the page: a new sending
    assert len(rows(cast.A, Document)) == 4


def test_a_long_file_name_is_shortened_before_its_extension(cast):
    """A name over 160 characters was cut at 160, so a long Greek name lost its «.pdf» and the file no
    longer said what it was. It is shortened before its extension."""
    name = ("Βεβαίωση-αποδοχών-εργαζομένου-" * 7)[:196] + ".pdf"
    response = upload(cast, name, pdf())
    assert response.status_code == 201, response.content
    [kept] = rows(cast.A, Document, id=response.json()["id"])
    assert len(kept.name) == 160 and kept.name == name[:156] + ".pdf"


# FILE-02: quarantined until a scan says clean; doubt is never clean -----------------------------------------------


def opened(cast, document_id, who="owner_a", what="view"):
    return cast.client(who).get(cast.page(cast.A, f"documents/{document_id}/{what}/"), headers=JSON)


def scan_state(cast, document_id):
    [document] = rows(cast.A, Document, id=document_id)
    return document.scan_state, document.scan_detail


def test_a_file_opens_only_after_the_scanner_read_the_stored_copy(cast, jobs, scanner):
    raw = f"{GOOD} synthetic invoice".encode()
    document_id = upload(cast, "invoice-2026-09.txt", raw).json()["id"]
    refused = opened(cast, document_id)
    assert (refused.status_code, refused.json()["error"]) == (423, "file_not_clean")
    assert scanner.scanned == []
    jobs.run()
    assert scanner.scanned == [raw]  # what was stored, decrypted: not what the request said
    assert scan_state(cast, document_id) == ("clean", "clamav_clean")
    shown = opened(cast, document_id)
    assert shown.status_code == 200 and shown.content == raw


@pytest.mark.parametrize("mode,detail", [("down", "scanner_unavailable"), ("error", "scanner_error")])
def test_a_scanner_that_cannot_answer_leaves_the_file_quarantined(cast, jobs, scanner, mode, detail):
    scanner.mode = mode
    document_id = upload(cast, "invoice-2026-09.txt", GOOD.encode()).json()["id"]
    jobs.run()
    assert scan_state(cast, document_id) == ("quarantined", detail)
    for who in ("owner_a", "admin"):
        assert opened(cast, document_id, who).status_code == 423


def test_a_client_file_is_not_given_to_the_ai_to_title_its_task(cast, jobs):
    """A title the model wrote from the file carried what it says to keys without content:read."""
    document_id = upload(cast, "invoice-2026-09.txt", GOOD.encode()).json()["id"]
    send(cast, "owner_a", "SYNTHETIC the file", document_id=document_id)
    jobs.run()
    assert scan_state(cast, document_id)[0] == "clean"
    assert rows(cast.A, AIJob) == []


def test_malware_is_rejected_and_never_served(cast, jobs):
    document_id = upload(cast, "invoice-2026-09.txt", b"synthetic " + MALWARE_MARKER).json()["id"]
    jobs.run()
    assert scan_state(cast, document_id) == ("rejected", "malware_found")
    for who in ("owner_a", "admin"):
        for what in ("view", "download"):
            assert opened(cast, document_id, who, what).status_code == 423


def test_a_refused_file_says_so_wherever_it_is_shown(cast, jobs):
    """The documents list, the conversation and the office's inbox give the file's name and its state, never a link
    that only refuses; the conversation's poll sees the scan end. A refused file read "awaiting check", its message
    linked to a page that refused it, and the office's task named no file."""
    document_id = upload(cast, "invoice-2026-09.txt", b"synthetic " + MALWARE_MARKER).json()["id"]
    feed = cast.client("owner_a").get(cast.page(cast.A, "api/messages/"), headers=JSON).json()["state"]
    jobs.run()
    reader = f"documents/{document_id}/reader/"
    for who, path in (
        ("owner_a", "documents/?from=you"),
        ("owner_a", "messages/"),
        ("admin", "office/inbox/"),
    ):
        shown = screen(cast, who, path).content.decode()
        assert "invoice-2026-09.txt" in shown and "Μπλοκαρίστηκε" in shown and reader not in shown, (
            who,
            path,
        )
    assert "Ελέγχεται" not in screen(cast, "owner_a", "documents/?from=you").content.decode()
    polled = (
        cast.client("owner_a").get(cast.page(cast.A, "api/messages/"), {"state": feed}, headers=JSON).json()
    )
    assert "Μπλοκαρίστηκε" in polled["messages"][-1]["html"]


@pytest.mark.parametrize(
    "path", ["notifications/preferences/", "office/decisions/", "office/admin/security/"]
)
def test_a_file_sent_where_none_is_taken_is_refused_before_it_is_stored(cast, tmp_path, path):
    who = "owner_a" if path.startswith("notifications") else "admin"
    response = cast.client(who).post(
        cast.page(cast.A, path),
        {"file": SimpleUploadedFile("big.txt", GOOD.encode()), "title": "SYNTHETIC", "proposal": "SYNTHETIC"},
        headers=JSON,
    )
    assert response.status_code == 400 and response.json()["error"] == "unexpected_file_field"
    assert stored_objects(tmp_path) == []  # every such request stored up to 64 MB that nothing used (id-7)


def test_a_stored_copy_that_changed_is_never_scanned_or_served(cast, jobs, scanner, tmp_path):
    document_id = upload(cast, "invoice-2026-09.txt", GOOD.encode()).json()["id"]
    [kept] = stored_objects(tmp_path)
    sealed = kept.read_bytes()
    kept.write_bytes(
        sealed[:-1] + bytes([sealed[-1] ^ 1])
    )  # one bit flipped: a byte set to 0 was 0 once in 256 runs
    jobs.run()
    assert scanner.scanned == []
    assert scan_state(cast, document_id) == ("quarantined", "storage_or_integrity_error")
    assert opened(cast, document_id).status_code == 423


def told(cast, key):
    return {n.recipient_id for n in rows(cast.A, Notification, event_key=key)}


def test_a_report_whose_file_is_malware_stops_and_the_office_is_told(cast, jobs, monkeypatch):
    office = Office(cast, jobs, monkeypatch, auto=True)
    submission = office.through(f"{GOOD} ".encode() + MALWARE_MARKER)
    assert (submission.status, submission.script_checks["errors"]) == ("exception", ["file_rejected"])
    assert rows(cast.A, AIJob) == []
    assert told(cast, f"publication-exception:{submission.id}") == {cast.admin.pk, cast.clerk.pk}


def test_a_payroll_report_waiting_for_a_person_is_told_only_to_staff_who_open_it(cast, jobs, monkeypatch):
    """The clerk has no payroll: the page of a payroll report is not theirs to open, nor its notices."""
    office = Office(cast, jobs, monkeypatch, auto=True)
    held = office.through(
        f"{GOOD}\nΠωλήσεις 41.300,00 €".encode(), summary="Πωλήσεις 48.210,40 €.", category="payroll"
    )
    stopped = office.through(f"{GOOD}\n{FOREIGN}".encode(), category="payroll")
    rejected = office.through(f"{GOOD} ".encode() + MALWARE_MARKER, category="payroll")
    assert (held.status, stopped.status, rejected.status) == ("ready", "exception", "exception")
    for key in (
        f"publication-review:{held.id}",
        f"publication-exception:{stopped.id}",
        f"publication-exception:{rejected.id}",
    ):
        assert told(cast, key) == {cast.admin.pk}, key
    assert cast.client("clerk").get(cast.page(cast.A, f"office/publish/{held.id}/")).status_code == 404


# FILE-03: everything a reader shows is checked, or a person looks -------------------------------------------------

READ = {
    # Word: every part with words, not only the body
    "word header": ("report-2026-09.docx", DOCX, word(parts={"word/header1.xml": word_part("hdr")})),
    "word footer": ("report-2026-09.docx", DOCX, word(parts={"word/footer1.xml": word_part("ftr")})),
    "word comment": (
        "report-2026-09.docx",
        DOCX,
        word(
            parts={
                "word/comments.xml": word_part(
                    "comments", f'<w:comment w:id="0">{paragraph(FOREIGN)}</w:comment>'
                )
            }
        ),
    ),
    "word footnote": (
        "report-2026-09.docx",
        DOCX,
        word(
            parts={
                "word/footnotes.xml": word_part(
                    "footnotes", f'<w:footnote w:id="1">{paragraph(FOREIGN)}</w:footnote>'
                )
            }
        ),
    ),
    "word text box": (
        "report-2026-09.docx",
        DOCX,
        word(f"<w:p><w:r><w:txbxContent>{paragraph(FOREIGN)}</w:txbxContent></w:r></w:p>"),
    ),
    "word deleted text": (
        "report-2026-09.docx",
        DOCX,
        word(f'<w:p><w:del w:id="1" w:author="x"><w:r><w:delText>{FOREIGN}</w:delText></w:r></w:del></w:p>'),
    ),
    "word properties": (
        "report-2026-09.docx",
        DOCX,
        word(
            parts={
                "docProps/core.xml": (
                    '<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
                    f'xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>{FOREIGN}</dc:title></cp:coreProperties>'
                )
            }
        ),
    ),
    "word list label": (
        "report-2026-09.docx",
        DOCX,
        word(
            parts={
                "word/numbering.xml": word_part(
                    "numbering",
                    f'<w:abstractNum w:abstractNumId="0"><w:lvl w:ilvl="0"><w:lvlText w:val="{FOREIGN} %1."/>'
                    "</w:lvl></w:abstractNum>",
                )
            }
        ),
    ),
    # Excel: every cell and every part beside the cells
    "excel later row": (
        "report-2026-09.xlsx",
        XLSX,
        sheet(lambda book, ws: ws.cell(row=400, column=7, value=FOREIGN)),
    ),
    "excel second sheet": (
        "report-2026-09.xlsx",
        XLSX,
        sheet(lambda book, ws: book.create_sheet("Β").cell(row=2, column=2, value=FOREIGN)),
    ),
    "excel comment": ("report-2026-09.xlsx", XLSX, sheet(comment)),
    "excel header": (
        "report-2026-09.xlsx",
        XLSX,
        sheet(lambda book, ws: setattr(ws.oddHeader.center, "text", FOREIGN)),
    ),
    "excel footer": (
        "report-2026-09.xlsx",
        XLSX,
        sheet(lambda book, ws: setattr(ws.oddFooter.left, "text", FOREIGN)),
    ),
    "excel number format": ("report-2026-09.xlsx", XLSX, sheet(number_format)),
    "excel properties": (
        "report-2026-09.xlsx",
        XLSX,
        sheet(lambda book, ws: setattr(book.properties, "title", FOREIGN)),
    ),
    # PDF: what a reader shows besides the page text
    "pdf second page": ("report-2026-09.pdf", PDF, pdf([GOOD, FOREIGN])),
    "pdf comment": (
        "report-2026-09.pdf",
        PDF,
        annotated(annotation("/Text", Contents=TextStringObject(FOREIGN))),
    ),
    "pdf link address": (
        "report-2026-09.pdf",
        PDF,
        annotated(
            annotation(
                "/Link",
                A=DictionaryObject(
                    {
                        NameObject("/S"): NameObject("/URI"),
                        NameObject("/URI"): TextStringObject("https://example.test/" + FOREIGN),
                    }
                ),
            )
        ),
    ),
    "pdf form value": ("report-2026-09.pdf", PDF, with_field(FOREIGN)),
    "pdf properties": (
        "report-2026-09.pdf",
        PDF,
        pdf(edit=lambda writer: writer.add_metadata({"/Title": FOREIGN})),
    ),
    "pdf bookmark": (
        "report-2026-09.pdf",
        PDF,
        pdf(edit=lambda writer: writer.add_outline_item(title=FOREIGN, page_number=0)),
    ),
    "pdf xmp": ("report-2026-09.pdf", PDF, with_xmp(FOREIGN)),
    "pdf xml form": (
        "report-2026-09.pdf",
        PDF,
        pdf(
            root={
                "/AcroForm": DictionaryObject(
                    {
                        NameObject("/Fields"): ArrayObject([]),
                        NameObject("/XFA"): TextStringObject(f"<xdp>{FOREIGN}</xdp>"),
                    }
                )
            }
        ),
    ),
    # HTML: text and the attributes a browser shows
    "html text": ("report-2026-09.html", HTML, html(f"<p>{FOREIGN}</p>")),
    "html image text": ("report-2026-09.html", HTML, html(f'<img alt="{FOREIGN}" src="data:,">')),
    "html tooltip": ("report-2026-09.html", HTML, html(f'<span title="{FOREIGN}">i</span>')),
    "html field value": ("report-2026-09.html", HTML, html(f'<input value="{FOREIGN}">')),
    "xml text": ("report-2026-09.xml", "application/xml", f"<r><a>{GOOD}</a><b>{FOREIGN}</b></r>".encode()),
}


@pytest.mark.parametrize("where", READ)
def test_another_clients_number_anywhere_a_reader_shows_text_is_caught(where):
    name, mime, raw = READ[where]
    assert "afm_mismatch" in findings(raw, name, mime)


INNER_BOOK = sheet(lambda book, ws: ws.cell(row=2, column=1, value=FOREIGN))  # another client's workbook
PRINTER_SETTINGS = "application/vnd.openxmlformats-officedocument.{}.printerSettings"
EMBEDDED = {
    "word object": (
        "report-2026-09.docx",
        DOCX,
        word(parts={"word/embeddings/oleObject1.bin": b"synthetic"}),
    ),
    "excel object": (
        "report-2026-09.xlsx",
        XLSX,
        sheet(parts={"xl/embeddings/Microsoft_Excel_Worksheet.xlsx": "x"}),
    ),
    # Office opens an embedded package by the type it declares, whatever its name
    "word package under another name": (
        "report-2026-09.docx",
        DOCX,
        word(
            parts={"word/payload.dat": INNER_BOOK},
            types={"word/payload.dat": XLSX},
            rels=f'<Relationship Id="rId9" Type="{OFFICE_RELS}/package" Target="payload.dat"/>',
        ),
    ),
    "word package declared as a picture": (
        "report-2026-09.docx",
        DOCX,
        word(
            parts={"word/media/image9.png": INNER_BOOK},
            types={"word/media/image9.png": "image/png"},
            rels=f'<Relationship Id="rId9" Type="{OFFICE_RELS}/package" Target="media/image9.png"/>',
        ),
    ),
    "word part of no picture or font type": (
        "report-2026-09.docx",
        DOCX,
        word(parts={"word/payload.dat": INNER_BOOK}, types={"word/payload.dat": "application/octet-stream"}),
    ),
    "word part declared as a workbook": (
        "report-2026-09.docx",
        DOCX,
        word(parts={"word/payload.dat": INNER_BOOK}, types={"word/payload.dat": XLSX}),
    ),
    "word object declared as a picture": (
        "report-2026-09.docx",
        DOCX,
        word(
            parts={"word/media/image9.png": INNER_BOOK},
            types={"word/media/image9.png": "image/png"},
            rels=f'<Relationship Id="rId9" Type="{OFFICE_RELS}/oleObject" Target="media/image9.png"/>',
        ),
    ),
    "word package declared as printer settings": (
        "report-2026-09.docx",
        DOCX,
        word(
            parts={"word/printerSettings/printerSettings1.bin": INNER_BOOK},
            types={"word/printerSettings/printerSettings1.bin": PRINTER_SETTINGS.format("wordprocessingml")},
            rels=f'<Relationship Id="rId9" Type="{OFFICE_RELS}/package" Target="printerSettings/printerSettings1.bin"/>',
        ),
    ),
    "pdf attachment": (
        "report-2026-09.pdf",
        PDF,
        pdf(edit=lambda writer: writer.add_attachment("a.txt", FOREIGN.encode())),
    ),
    "pdf attached file note": ("report-2026-09.pdf", PDF, annotated(annotation("/FileAttachment"))),
    "pdf media": ("report-2026-09.pdf", PDF, annotated(annotation("/RichMedia"))),
}


@pytest.mark.parametrize("what", EMBEDDED)
def test_an_embedded_file_goes_to_a_person(what):
    name, mime, raw = EMBEDDED[what]
    assert findings(raw, name, mime) == {"embedded_object_requires_manual_review"}


def test_pictures_fonts_printer_settings_and_a_signature_mark_need_no_person():
    """Bytes Office keeps and never reads out. Excel saves a page setup's printer settings as printerSettings1.bin,
    declared by its extension: a workbook printed once was refused as an embedded object."""
    raw = word(
        parts={
            "word/media/image1.png": b"\x89PNG synthetic",
            "word/fonts/font1.odttf": b"synthetic",
            "_xmlsignatures/origin.sigs": b"",
            "word/printerSettings/printerSettings1.bin": b"synthetic",
        },
        types={
            "word/media/image1.png": "image/png",
            "word/fonts/font1.odttf": "application/vnd.openxmlformats-officedocument.obfuscatedFont",
            "_xmlsignatures/origin.sigs": "application/vnd.openxmlformats-package.digital-signature-origin",
            "word/printerSettings/printerSettings1.bin": PRINTER_SETTINGS.format("wordprocessingml"),
        },
    )
    assert findings(raw, "report-2026-09.docx", DOCX) == set()
    by_extension = (
        f'<Default Extension="bin" ContentType="{PRINTER_SETTINGS.format("spreadsheetml")}"/></Types>'
    )
    book = sheet(
        patch={"[Content_Types].xml": lambda xml: xml.replace("</Types>", by_extension)},
        parts={"xl/printerSettings/printerSettings1.bin": "synthetic"},
    )
    assert findings(book, "report-2026-09.xlsx", XLSX) == set()


def nested_bookmarks(levels):
    """A PDF whose bookmarks nest `levels` deep, with another client's number in the deepest title."""

    def edit(writer):
        parent = None
        for level in range(levels):
            parent = writer.add_outline_item(
                title=FOREIGN if level == levels - 1 else f"Ενότητα {level}", page_number=0, parent=parent
            )

    return pdf(edit=edit)


def test_bookmarks_deeper_than_the_check_reads_go_to_a_person():
    assert "afm_mismatch" in findings(nested_bookmarks(21), "report-2026-09.pdf", PDF)
    assert findings(nested_bookmarks(22), "report-2026-09.pdf", PDF) == {"pdf_requires_manual_review"}


UNREAD = {
    "word tooltip": (
        "report-2026-09.docx",
        DOCX,
        word(
            f'<w:p><w:hyperlink w:anchor="top" w:tooltip="{FOREIGN}">'
            "<w:r><w:t>Δείτε</w:t></w:r></w:hyperlink></w:p>"
        ),
    ),
    "word picture description": (
        "report-2026-09.docx",
        DOCX,
        word(
            f'<w:p><w:r><w:drawing><wp:inline><wp:docPr id="1" name="Picture 1" descr="{FOREIGN}"/></wp:inline>'
            "</w:drawing></w:r></w:p>"
        ),
    ),
    "excel sheet name": ("report-2026-09.xlsx", XLSX, sheet(lambda book, ws: setattr(ws, "title", FOREIGN))),
    "excel input prompt": (
        "report-2026-09.xlsx",
        XLSX,
        sheet(validation(type="list", formula1='"Ναι,Όχι"', showInputMessage=True, prompt=FOREIGN)),
    ),
    "excel list choices": (
        "report-2026-09.xlsx",
        XLSX,
        sheet(validation(type="list", formula1=f'"{FOREIGN},Όχι"')),
    ),
    "excel tooltip": ("report-2026-09.xlsx", XLSX, sheet(tooltip)),
    "excel picture description": (
        "report-2026-09.xlsx",
        XLSX,
        sheet(parts={"xl/drawings/drawing1.xml": PICTURE_DESCRIPTION}),
    ),
    # and beside them: a link's address, a button's caption, the source rows a pivot table keeps
    "word link address": (
        "report-2026-09.docx",
        DOCX,
        word(
            '<w:p><w:hyperlink r:id="rId9"><w:r><w:t>Δείτε</w:t></w:r></w:hyperlink></w:p>',
            rels=f'<Relationship Id="rId9" Type="{OFFICE_RELS}/hyperlink" Target="https://example.test/?AFM=094000002" '
            'TargetMode="External"/>',
        ),
    ),
    "excel button caption": (
        "report-2026-09.xlsx",
        XLSX,
        sheet(
            parts={
                "xl/drawings/vmlDrawing1.vml": (
                    f'<xml xmlns:v="urn:schemas-microsoft-com:vml"><v:shape><v:textbox><div>{FOREIGN}</div></v:textbox>'
                    "</v:shape></xml>"
                )
            }
        ),
    ),
    "excel pivot source rows": (
        "report-2026-09.xlsx",
        XLSX,
        sheet(
            parts={
                "xl/pivotCache/pivotCacheRecords1.xml": (
                    '<pivotCacheRecords xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" count="1">'
                    f'<r><s v="{FOREIGN}"/></r></pivotCacheRecords>'
                )
            }
        ),
    ),
}


@pytest.mark.parametrize("where", UNREAD)
def test_words_office_shows_from_attributes_are_caught_too(where):
    name, mime, raw = UNREAD[where]
    assert stopped(raw, name, mime)


# Content Word imports and the results Excel shows ---------------------------------------------------

ALT_CHUNK = word(
    '<w:altChunk r:id="rId9"/>',
    parts={"word/import.htm": f"<html><body><p>{FOREIGN} SYNTHETIC payroll</p></body></html>"},
    rels=f'<Relationship Id="rId9" Type="{OFFICE_RELS}/aFChunk" Target="import.htm"/>',
)
CACHED_RESULT = sheet(formula, patch={"xl/worksheets/sheet1.xml": cached})


def test_word_alternative_content_is_checked_or_refused():
    assert stopped(ALT_CHUNK, "report-2026-09.docx", DOCX)


def test_an_excel_formulas_stored_result_is_checked_or_refused():
    with zipfile.ZipFile(io.BytesIO(CACHED_RESULT)) as package:
        given(
            FOREIGN in package.read("xl/worksheets/sheet1.xml").decode(), "the stored result is in the file"
        )
    assert stopped(CACHED_RESULT, "report-2026-09.xlsx", XLSX)


# The same, spelled another way ---------------------------------------------------------------------------------


def array_formula(cell):
    """Cell A2 as an array formula, `cell` its inner XML (formula and stored result)."""
    return lambda xml: re.sub(r'<c r="A2"[^>]*>.*?</c>', f'<c r="A2" t="str">{cell}</c>', xml, flags=re.S)


SPREADSHEET = "application/vnd.openxmlformats-officedocument.spreadsheetml"
# A shared string whose phonetic guide, shown above the cell, names another client.
PHONETIC = (
    '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" count="1" uniqueCount="1">'
    f'<si><t>i</t><rPh sb="0" eb="1"><t>{FOREIGN}</t></rPh></si></sst>'
)
SPELLED = {
    "word import, its type written with a character reference": word(
        '<w:altChunk r:id="rId9"/>',
        parts={"word/import.htm": f"<html><body><p>{FOREIGN}</p></body></html>"},
        rels=f'<Relationship Id="rId9" Type="{OFFICE_RELS}/aF&#x43;hunk" Target="import.htm"/>',
    ),
    "word import under another relationship": word(
        '<w:altChunk r:id="rId9"/>',
        parts={"word/import.htm": f"<html><body><p>{FOREIGN}</p></body></html>"},
        rels=f'<Relationship Id="rId9" Type="{OFFICE_RELS}/package" Target="import.htm"/>',
    ),
    "word header named like the settings": word(
        parts={"word/settings.xml": word_part("hdr")}, types={"word/settings.xml": word_type("header")}
    ),
    "word header in capitals": word(
        parts={"word/header1.XML": word_part("hdr")}, types={"word/header1.XML": word_type("header")}
    ),
    "word header with another ending": word(
        parts={"word/header1.dat": word_part("hdr")}, types={"word/header1.dat": word_type("header")}
    ),
    "word header named like relationships": word(
        parts={"word/header1.rels": word_part("hdr")}, types={"word/header1.rels": word_type("header")}
    ),
    "excel phonetic guide": sheet(
        formula,
        parts={"xl/sharedStrings.xml": PHONETIC},
        patch={
            "[Content_Types].xml": lambda xml: xml.replace(
                "</Types>",
                f'<Override PartName="/xl/sharedStrings.xml" '
                f'ContentType="{SPREADSHEET}.sharedStrings+xml"/></Types>',
            ),
            "xl/_rels/workbook.xml.rels": lambda xml: xml.replace(
                "</Relationships>",
                '<Relationship Id="rId9" Type="'
                f'{OFFICE_RELS}/sharedStrings" Target="sharedStrings.xml"/>'
                "</Relationships>",
            ),
            "xl/worksheets/sheet1.xml": lambda xml: re.sub(
                r'<c r="A2"[^>]*>.*?</c>', '<c r="A2" t="s"><v>0</v></c>', xml, flags=re.S
            ),
        },
    ),
    "excel phonetic guide in the cell": sheet(
        formula,
        patch={
            "xl/worksheets/sheet1.xml": lambda xml: re.sub(
                r'<c r="A2"[^>]*>.*?</c>',
                f'<c r="A2" t="inlineStr"><is><t>i</t><rPh sb="0" eb="1"><t>{FOREIGN}</t></rPh></is></c>',
                xml,
                flags=re.S,
            )
        },
    ),
    "excel array formula": sheet(
        formula, patch={"xl/worksheets/sheet1.xml": array_formula(f'<f t="array" ref="A2">"{FOREIGN}"</f>')}
    ),
    "excel array formula result": sheet(
        formula,
        patch={"xl/worksheets/sheet1.xml": array_formula(f'<f t="array" ref="A2">A1</f><v>{FOREIGN}</v>')},
    ),
}


@pytest.mark.parametrize("what", SPELLED)
def test_office_content_is_read_however_the_package_spells_it(what):
    excel = what.startswith("excel")
    assert stopped(SPELLED[what], "report-2026-09." + ("xlsx" if excel else "docx"), XLSX if excel else DOCX)


def test_a_workbook_is_refused_as_soon_as_its_text_passes_the_limit():
    long = os.urandom(16_000).hex()  # 32,000 characters that do not compress a hundredfold

    def fill(book, ws):
        for row in range(2, 42):  # 40 cells of the one shared string: 1,280,000 characters
            ws.cell(row=row, column=1, value=long)
        ws.cell(row=400_000, column=1, value="end")  # past the cell limit: reached only by reading on

    assert findings(sheet(fill), "report-2026-09.xlsx", XLSX) == {"missing_or_oversized_extracted_text"}


def test_a_report_hiding_another_clients_payroll_never_publishes_itself(cast, jobs, monkeypatch):
    office = Office(cast, jobs, monkeypatch, auto=True)
    model = Model()
    submission = office.through(ALT_CHUNK, "report-2026-09.docx", model)
    given(not model.failures, "the DGX worker ran")
    assert submission.status != "published"


# What the parsers log --------------------------------------------------------------------------------------


@contextmanager
def diagnostics(name=""):
    """What reaches the named logger (the root by default, as its console handler would print it) or is warned while
    the block runs."""
    lines = []

    class Keep(logging.Handler):
        def emit(self, record):
            lines.append(record.getMessage())

    keep = Keep()
    logger = logging.getLogger(name)
    logger.addHandler(keep)
    try:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            yield lines
        lines.extend(str(w.message) for w in caught)
    finally:
        logger.removeHandler(keep)


def test_a_malformed_pdf_form_keeps_its_words_out_of_the_logs():
    raw = pdf(root={"/AcroForm": TextStringObject(f"SYNTHETIC-SECRET {FOREIGN} salary")})
    with diagnostics("pypdf") as said, diagnostics() as lines:
        try:
            extract_text(raw, PDF)
        except DomainError:
            pass
    given(any("SYNTHETIC-SECRET" in line for line in said), "the parser logged the words")
    assert not any("SYNTHETIC-SECRET" in line for line in lines)


CUSTOM_PROPERTY = (
    '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/custom-properties" '
    'xmlns:vt="http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes"><property '
    f'fmtid="{{D5CDD505-2E9C-101B-9397-08002B2CF9AE}}" pid="2" name="SYNTHETIC-SECRET {FOREIGN}">'
    "<vt:blob>AAAA</vt:blob></property></Properties>"
)


def with_custom_properties(xml):
    return xml.replace(
        "</Relationships>",
        f'<Relationship Id="rIdC" Type="{OFFICE_RELS}/custom-properties" '
        'Target="docProps/custom.xml"/></Relationships>',
    )


def test_a_workbooks_words_stay_out_of_the_parsers_warnings():
    """B3's second route: the workbook reader warns with a custom property's name (the print-area warning Pro named
    fires only for a missing value). Extraction and the numbers import keep it in."""
    from openpyxl import load_workbook
    from apps.numbers.importers import parse_export

    raw = sheet(parts={"docProps/custom.xml": CUSTOM_PROPERTY}, patch={"_rels/.rels": with_custom_properties})
    with diagnostics() as said:
        load_workbook(io.BytesIO(raw), read_only=True).close()
    given(any("SYNTHETIC-SECRET" in line for line in said), "the workbook reader warned with the words")
    mapping = {"afm": "A", "period": "B", "figures": {"Έσοδα": {"column": "C"}}}
    with diagnostics() as lines:
        for parse in (
            lambda: extract_text(raw, XLSX),
            lambda: parse_export(raw, "xlsx", mapping, "094000001", "2026-09"),
        ):
            try:
                parse()
            except DomainError:
                pass
    assert not any("SYNTHETIC-SECRET" in line for line in lines)


# FILE-04: budgets count what is really read, and refuse instead of cutting ---------------------------------------


def test_a_workbook_too_large_to_read_whole_goes_to_a_person():
    raw = sheet(
        lambda book, ws: ws.cell(row=300_001, column=1, value="x")
    )  # one cell, 300,000 empty rows before it
    assert findings(raw, "report-2026-09.xlsx", XLSX) == {"workbook_requires_manual_review"}


def test_a_workbook_that_understates_its_size_is_read_to_its_real_end():
    raw = sheet(
        lambda book, ws: ws.cell(row=60, column=1, value=FOREIGN),
        patch={
            "xl/worksheets/sheet1.xml": lambda xml: re.sub(
                r'<dimension ref="[^"]*"', '<dimension ref="A1:A1"', xml
            )
        },
    )
    with zipfile.ZipFile(io.BytesIO(raw)) as package:
        given(
            '<dimension ref="A1:A1"' in package.read("xl/worksheets/sheet1.xml").decode(),
            "the size is understated",
        )
    assert "afm_mismatch" in findings(raw, "report-2026-09.xlsx", XLSX)


def test_a_pdf_of_more_than_a_hundred_pages_goes_to_a_person():
    assert findings(pdf([GOOD] + ["x"] * 100), "report-2026-09.pdf", PDF) == {"pdf_requires_manual_review"}
    assert findings(pdf([GOOD] + ["x"] * 99), "report-2026-09.pdf", PDF) == set()


def test_a_pdf_that_asks_for_a_password_is_refused():
    raw = pdf(edit=lambda writer: writer.encrypt(user_password="synthetic", owner_password="synthetic-owner"))
    assert findings(raw, "report-2026-09.pdf", PDF) == {"pdf_requires_manual_review"}


def test_a_pdf_locked_only_against_changes_is_read_like_any_other():
    """Every reader opens it without a password, the client's app included. It was refused as locked,
    and an office suite makes one whenever it restricts editing or copying."""
    locked = pdf(
        edit=lambda writer: writer.encrypt(
            user_password="",
            owner_password="synthetic",
            algorithm="AES-256",
            permissions_flag=UserAccessPermissions.PRINT,
        )
    )
    assert findings(locked, "report-2026-09.pdf", PDF) == set()
    other = pdf(
        [f"{FOREIGN} period 2026-09"],
        edit=lambda writer: writer.encrypt(user_password="", owner_password="synthetic", algorithm="AES-256"),
    )
    assert "afm_mismatch" in findings(
        other, "report-2026-09.pdf", PDF
    )  # its text is checked, not waved through


def test_text_beyond_the_limit_is_refused_not_cut():
    long = (GOOD + " " + "x" * 1_000_000).encode()
    assert findings(long, "report-2026-09.txt", "text/plain") == {"missing_or_oversized_extracted_text"}
    # Text that does not compress a hundredfold, or the archive check refuses it first.
    office_long = word(
        parts={
            f"word/header{i}.xml": word_part("hdr", paragraph(os.urandom(150_000).hex())) for i in range(4)
        }
    )
    assert findings(office_long, "report-2026-09.docx", DOCX) == {"missing_or_oversized_extracted_text"}


def test_a_file_without_readable_text_goes_to_a_person():
    assert findings(docx(""), "report-2026-09.docx", DOCX) == {"missing_or_oversized_extracted_text"}
    assert findings(b"\x89PNG\r\n\x1a\nsynthetic", "scan-2026-09.png", "image/png") == {
        "format_requires_manual_review"
    }


def test_a_report_beyond_what_the_model_reads_needs_a_person(cast, jobs, monkeypatch):
    office, model = Office(cast, jobs, monkeypatch, auto=True), Model()
    submission = office.through((GOOD + "\n" + "λ " * 30_100).encode(), model=model)  # 60,200 characters
    assert "text_beyond_ai_limit" in submission.script_checks["review_required"]
    assert submission.status == "ready"
    read = [data["document_text"] for data, _contract in model.calls]
    assert (
        len(read) == 2 and read[0] == read[1] and len(read[0]) == AI_TEXT_LIMIT
    )  # both checks read the same


# FILE-05: the exact bytes and the words beside them, through both checks ------------------------------------------


def test_a_report_named_for_its_client_and_period_passes_the_ai_check_too(cast, jobs, monkeypatch):
    """The scripted check takes the AFM and period from the file's name, as the office names its files, but
    the AI check read only the text, found neither, and the report stopped for good."""
    office = Office(cast, jobs, monkeypatch, auto=True)
    submission = office.through(
        "Συνθετική αναφορά χωρίς στοιχεία ταυτότητας στο κείμενο.".encode(),
        name=f"report_{cast.A.afm}_2026-09.txt",
    )
    assert submission.script_checks["ok"] and submission.status == "published"


def test_a_matching_report_publishes_itself_only_after_both_checks(cast, jobs, monkeypatch):
    office = Office(cast, jobs, monkeypatch, auto=True)
    raw = f"{GOOD}\nΣυνθετική μηνιαία αναφορά.".encode()
    submission_id = office.send(raw, title="Μηνιαία αναφορά Σεπτεμβρίου", summary="Η εικόνα του μήνα.")
    assert office.submission(submission_id).status == "received"
    office.scan()
    submission = office.submission(submission_id)
    assert submission.status == "awaiting_ai" and submission.script_checks["ok"]
    [job] = rows(cast.A, AIJob, kind="publication_check")
    assert job.status == "queued" and job.source_snapshot == {str(submission.document_id): sha(raw)}
    model = Model()
    hub = office.check(model)
    assert hub.found and not model.failures and not hub.refused
    first, second = model.calls
    # The file and its name, never the expected tax number or period (no anchoring); the name is evidence.
    assert first[0] == {"file_name": "report-2026-09.txt", "document_text": raw.decode()}
    assert second[0]["shown_to_client"]["summary"] == "Η εικόνα του μήνα."
    submission = office.submission(submission_id)
    assert submission.status == "published"
    version = submission.version
    assert (version.status, version.title, version.number) == ("published", "Μηνιαία αναφορά Σεπτεμβρίου", 1)
    assert rows(cast.A, Document, id=submission.document_id)[0].published
    told = {n.recipient_id for n in rows(cast.A, Notification, event_key=f"publication:{version.id}")}
    assert told == {cast.owner_a.pk, cast.rep.pk}


def test_a_payroll_report_is_announced_only_to_those_with_payroll(cast, jobs, monkeypatch):
    office = Office(cast, jobs, monkeypatch, auto=True)
    submission = office.through(GOOD.encode(), category="payroll")
    assert submission.status == "published" and submission.deliverable.right == "payroll"
    told = {
        n.recipient_id for n in rows(cast.A, Notification, event_key=f"publication:{submission.version_id}")
    }
    assert told == {cast.owner_a.pk}  # the representative has no payroll right and cannot open it


def test_without_the_automatic_scope_a_person_publishes_the_checked_report(cast, jobs, monkeypatch):
    office = Office(cast, jobs, monkeypatch)
    submission = office.through(GOOD.encode())
    assert submission.status == "ready"
    response = cast.client("admin").post(
        cast.page(cast.A, f"office/publish/{submission.id}/approve/"),
        {"version": 1, "note": ""},
        content_type="application/json",
        headers=JSON,
    )
    assert response.status_code == 200, response.content
    assert office.submission(submission.id).status == "published"


def test_a_report_published_by_mistake_is_withdrawn_with_the_office_reason(cast, jobs, monkeypatch):
    """The containment action, from the submission's page: its page and file close for the client at once, the reason
    stays with the office, and a second withdrawal is refused."""
    office = Office(cast, jobs, monkeypatch, auto=True)
    submission = office.through(GOOD.encode())
    withdraw = f"office/versions/{submission.version_id}/withdraw/"

    def shown(who, path):
        return cast.client(who).get(cast.page(cast.A, path))

    assert withdraw in shown("admin", f"office/publish/{submission.id}/").content.decode()
    assert post(cast, "admin", withdraw, {"note": " "}).json()["error"] == "note_required"
    done = post(cast, "admin", withdraw, {"note": "SYNTHETIC: sent for the wrong month"})
    assert done.status_code == 200 and done.json()["redirect"].endswith(f"office/publish/{submission.id}/")
    assert shown("owner_a", f"numbers/{submission.version_id}/").status_code == 404
    assert opened(cast, submission.document_id).status_code == 404
    office_page = shown("admin", f"office/publish/{submission.id}/").content.decode()
    assert "SYNTHETIC: sent for the wrong month" in office_page and withdraw not in office_page
    assert post(cast, "admin", withdraw, {"note": "SYNTHETIC again"}).status_code == 409


def test_the_publication_pages_say_a_report_was_published_and_then_withdrawn(cast, jobs, monkeypatch):
    office = Office(cast, jobs, monkeypatch, auto=True)
    submission = office.through(GOOD.encode())
    detail = f"office/publish/{submission.id}/"
    published = screen(cast, "admin", detail).content.decode()
    assert f"{detail}approve/" not in published and "Η έκδοση 1 δημοσιεύτηκε" in published
    post(
        cast,
        "admin",
        f"office/versions/{submission.version_id}/withdraw/",
        {"note": "SYNTHETIC: the wrong month"},
    )
    for path in (detail, "office/publish/"):
        shown = screen(cast, "admin", path).content.decode()
        assert "Αποσύρθηκε" in shown and "Δημοσιεύτηκε" not in shown, path


def stopped_before_the_model(office, submission):
    business = office.cast.A
    assert submission.status == "exception"
    assert rows(business, AIJob) == []
    assert rows(business, OfficeAlert, kind="publication_exception", subject_id=submission.id)
    return submission.script_checks["errors"]


def test_a_report_naming_another_client_stops_before_the_model(cast, jobs, monkeypatch):
    office = Office(cast, jobs, monkeypatch, auto=True)
    assert "afm_mismatch" in stopped_before_the_model(office, office.through(f"{GOOD}\n{FOREIGN}".encode()))


def test_words_beside_the_file_naming_another_client_stop_it(cast, jobs, monkeypatch):
    office = Office(cast, jobs, monkeypatch, auto=True)
    submission = office.through(GOOD.encode(), summary=f"Σύνοψη για {FOREIGN}.")
    assert stopped_before_the_model(office, submission) == ["envelope_foreign_afm"]


def test_a_file_other_than_the_one_announced_stops(cast, jobs, monkeypatch):
    office = Office(cast, jobs, monkeypatch, auto=True)
    submission = office.through(GOOD.encode(), sha256=sha(b"another file"))
    assert stopped_before_the_model(office, submission) == ["integrity_mismatch"]


def test_a_report_the_check_cannot_read_whole_tells_the_office_why(cast, jobs, monkeypatch):
    office = Office(cast, jobs, monkeypatch, auto=True)
    submission = office.through(nested_bookmarks(22), "report-2026-09.pdf")
    assert stopped_before_the_model(office, submission) == ["pdf_requires_manual_review"]
    [alert] = rows(cast.A, OfficeAlert, kind="publication_exception", subject_id=submission.id)
    assert alert.detail == "pdf_requires_manual_review"  # not one code for every reason (files-1)
    shown = cast.client("admin").get(cast.page(cast.A, f"office/publish/{submission.id}/")).content.decode()
    assert "σελιδοδείκτες" in shown and "Σε αναμονή του ελέγχου AI" not in shown  # it never reached the model
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    with CaptureQueriesContext(
        connection
    ) as queries:  # an alert needs its subject's rights, not the file's text
        assert cast.client("admin").get(cast.page(cast.A, "office/alerts/")).status_code == 200
    assert not [query for query in queries if '"documents_document"."text_enc"' in query["sql"]]


def test_the_same_file_twice_is_a_duplicate(cast, jobs, monkeypatch):
    office = Office(cast, jobs, monkeypatch, auto=True)
    assert office.through(GOOD.encode()).status == "published"
    again = office.through(GOOD.encode())
    assert again.status == "exception" and again.script_checks["errors"] == ["duplicate"]


def test_an_older_report_sent_again_is_the_way_back_to_it(cast, jobs, monkeypatch):
    """Sending the older file again is the deliberate way back to it, yet the duplicate check refused it. The
    current report's file sent again, or one report's file sent as another report (even a file it replaced), is still a
    duplicate."""
    office = Office(cast, jobs, monkeypatch, auto=True)
    corrected = f"{GOOD}\nΔιορθωμένη έκδοση".encode()
    assert office.through(GOOD.encode(), source_ref="synthetic-restore").status == "published"
    assert office.through(corrected, source_ref="synthetic-restore").status == "published"
    assert office.through(corrected, source_ref="synthetic-restore").script_checks["errors"] == ["duplicate"]
    back = office.through(GOOD.encode(), source_ref="synthetic-restore")
    assert back.status == "published" and back.version.number == 3
    assert office.through(corrected, source_ref="synthetic-other").script_checks["errors"] == ["duplicate"]


def test_an_amount_in_the_words_that_the_file_lacks_needs_a_person(cast, jobs, monkeypatch):
    office = Office(cast, jobs, monkeypatch, auto=True)
    submission = office.through(f"{GOOD}\nΠωλήσεις 41.300,00 €".encode(), summary="Πωλήσεις 48.210,40 €.")
    assert submission.status == "ready"  # not published: a person reads the page first
    assert submission.script_checks["review_required"] == ["amounts_not_in_document"]
    assert submission.script_checks["unsupported_amounts"] == ["48.210,40"]
    assert rows(cast.A, OfficeAlert, kind="publication_review", subject_id=submission.id)


@pytest.mark.parametrize(
    "answer",
    [
        {"afm": {"afm": "094000002", "period": "2026-09", "evidence": "x", "conflicts": []}},
        {"afm": {"afm": "094000001", "period": "2026-08", "evidence": "x", "conflicts": []}},
        {"afm": {"afm": "094000001", "period": "2026-09", "evidence": "", "conflicts": []}},
        {"afm": {"afm": "094000001", "period": "2026-09", "evidence": "x", "conflicts": ["two tax numbers"]}},
        {"consistent": {"consistent": False, "reason": "the summary names another business"}},
        {"consistent": {"consistent": "true", "reason": "a string is not a verdict"}},
    ],
    ids=[
        "other tax number",
        "other period",
        "no evidence",
        "conflicts",
        "words inconsistent",
        "not a boolean",
    ],
)
def test_a_model_answer_that_does_not_confirm_everything_stops_publication(cast, jobs, monkeypatch, answer):
    office = Office(cast, jobs, monkeypatch, auto=True)
    model = Model(**answer)
    submission = office.through(GOOD.encode(), model=model)
    assert not model.failures
    assert submission.status == "exception"
    assert rows(cast.A, Version) == []


class Paused(Model):
    """Answers, while the hub refuses the job's heartbeat meanwhile: the AI was paused."""

    def __call__(self, data, contract, lost=None):
        answer = super().__call__(data, contract, lost)
        lost.set()
        return answer


def test_a_job_the_hub_stopped_meanwhile_asks_the_model_nothing_more(cast, jobs, monkeypatch):
    """The consistency question still went to the model after the heartbeat was refused."""
    office = Office(cast, jobs, monkeypatch, auto=True)
    submission_id = office.send(GOOD.encode())
    office.scan()
    model = Paused()
    hub = office.check(model)
    assert len(model.calls) == 1 and [str(error) for error in model.failures] == [
        "Lease heartbeat failed; no further model request"
    ]
    assert not [path for _, path in hub.sent if path.endswith("/result/")]
    assert office.submission(submission_id).status != "published" and rows(cast.A, Version) == []


def test_a_verdict_for_other_words_than_the_ones_checked_does_not_publish(cast, jobs, monkeypatch):
    """The worker's result is for the right file, but confirms the digest of other words beside it."""
    office = Office(cast, jobs, monkeypatch, auto=True)
    raw = GOOD.encode()
    submission_id = office.send(raw, summary="Η εικόνα του μήνα.")
    office.scan()
    other = envelope_digest(publication_envelope(sha(raw), {"title": "x", "summary": "Άλλη σύνοψη."}))
    import dgx.worker as worker

    process = worker.process

    def tampered(job, hub, base, temp, lost):
        result = process(job, hub, base, temp, lost)
        assert result["envelope_confirmed"]
        result["envelope_sha256"] = other
        return result

    monkeypatch.setattr(worker, "process", tampered)
    model = Model()
    office.check(model)
    assert not model.failures
    assert office.submission(submission_id).status == "exception"
    assert rows(cast.A, Version) == []


B5_EXPORT = b"afm,period,sales,expenses\n094000001,2026-09,100000,60000\n"


def numbers_mapping(sales, expenses):
    return {
        "afm": "afm",
        "period": "period",
        "figures": {
            "Πωλήσεις": {"column": sales, "explanation": "Έσοδα από πωλήσεις της περιόδου", "unit": "EUR"},
            "Έξοδα": {"column": expenses, "explanation": "Έξοδα της περιόδου", "unit": "EUR"},
        },
    }


def test_the_consistency_check_can_tell_a_swapped_mapping_apart(cast, jobs, monkeypatch):
    office = Office(cast, jobs, monkeypatch, auto=True)
    shown = []

    def verdict(data):
        shown.append(data["shown_to_client"])
        return {"consistent": True, "reason": "synthetic"}

    reading = {"afm": "094000001", "period": "2026-09", "evidence": "094000001,2026-09", "conflicts": []}
    right = office.through(
        B5_EXPORT,
        "numbers-094000001-2026-09.csv",
        Model(afm=reading, consistent=verdict),
        mapping=numbers_mapping("sales", "expenses"),
    )
    swapped = office.through(
        B5_EXPORT + b"\n",
        "numbers-094000001-2026-09.csv",
        Model(afm=reading, consistent=verdict),
        mapping=numbers_mapping("expenses", "sales"),
    )
    given(right.status == swapped.status == "published", "both mappings published")
    figures = {d.version_id: d.figures for d in rows(cast.A, Dataset)}
    given(
        figures[swapped.version_id]["Πωλήσεις"]["value"] == "60000",
        "the swapped mapping shows expenses as sales",
    )
    assert shown[0] != shown[1]


# FILE-06: active HTML needs a person who looked; a client's upload never runs scripts -----------------------------

REVIEW = {
    "script": ("<script>document.title='x'</script>", "active_script"),
    "handler": ('<p onclick="x()">i</p>', "active_script"),
    "script address": ('<a href="javascript:x()">i</a>', "active_script"),
    "script address split by a tab": ('<a href=" java\tscript:x()">i</a>', "active_script"),
    "refresh": ('<meta http-equiv="refresh" content="0;url=data:,x">', "active_script"),
    "refresh in capitals": ('<META HTTP-EQUIV=" Refresh" content="0;url=data:,x">', "active_script"),
    "image": ('<img src="data:image/png;base64,AAAA" alt="">', "embedded_media"),
    "image button": (
        '<form><INPUT Type="IMAGE" src="data:image/png;base64,AAAA" alt="ok"></form>',
        "embedded_media",
    ),
    "table background": (
        '<table background="data:image/png;base64,AAAA"><tr><td>i</td></tr></table>',
        "embedded_media",
    ),
    "frame": ('<iframe src="data:,x"></iframe>', "embedded_media"),
    "svg reference": ('<svg><use href="#x"/></svg>', "embedded_media"),
    "generated text": (f'<style>p::after{{content:"{FOREIGN}"}}</style>', "css_generated_text"),
    "background image": ('<p style="background:url(data:,x)">i</p>', "embedded_media"),
    "imported style": ('<style>@import "x.css";</style>', "embedded_media"),
    "escaped style": ('<style>p{c\\6f ntent:"x"}</style>', "css_unreadable"),
    "style comment": ("<style>/* x */p{}</style>", "css_unreadable"),
    "drawing with its text in CDATA": (f"<svg><text><![CDATA[{FOREIGN}]]></text></svg>", "unread_shown_text"),
    "formula with its text in CDATA": (
        f"<math><mtext><![CDATA[{FOREIGN}]]></mtext></math>",
        "unread_shown_text",
    ),
    "formula quoting an attribute": (f'<math><ms lquote="{FOREIGN}">i</ms></math>', "embedded_media"),
    "list numbered from another value": ('<ol start="94000002"><li>i</li></ol>', "unread_shown_text"),
    "list item numbered from another value": ('<ol><li value="94000002">i</li></ol>', "unread_shown_text"),
    "list counter set by style": (
        "<style>ol{counter-reset:list-item 94000001}</style><ol><li>i</li></ol>",
        "unread_shown_text",
    ),
    "markup shown as written": (f'<xmp><b data-x="{FOREIGN}"></b></xmp>', "unread_shown_text"),
    "the rest shown as written": (f'<plaintext><b data-x="{FOREIGN}">', "unread_shown_text"),
    "text box shown as written": (f'<textarea><b data-x="{FOREIGN}"></b></textarea>', "unread_shown_text"),
}


@pytest.mark.parametrize("what", REVIEW)
def test_html_a_text_check_cannot_read_needs_a_rendered_review(what):
    body, reason = REVIEW[what]
    assert reason in html_review_reasons(html(body))


def test_plain_html_and_broken_html():
    assert html_review_reasons(html("<p>Απλό κείμενο.</p>")) == []
    assert html_review_reasons(b"\xff\xfe<p>x</p>") == ["unparseable_html"]


def test_a_page_that_declares_its_headers_holds_no_code():
    """Every page an office suite exports declares its type in a meta header; only a refresh acts. Calling the
    rest "code" sent each such page to a person with a false reason."""
    headers = (
        '<meta http-equiv="Content-Type" content="text/html; charset=utf-8">'
        '<meta http-equiv="X-UA-Compatible" content="IE=edge"><p>Απλό κείμενο.</p>'
    )
    assert html_review_reasons(html(headers)) == []


def test_a_chart_is_read_by_both_checks_and_needs_no_rendered_review():
    """The office's dashboards draw charts as inline SVG with text labels. Both checks read the labels, so a chart
    naming another client is stopped, and a dashboard publishes without a person."""
    from tools.synthetic_dashboards import build_all

    for name, raw in build_all("094000001", "2026-09").values():
        assert html_review_reasons(raw) == [] and findings(raw, name, HTML) == set(), name
    chart = html(
        f'<svg viewBox="0 0 90 30"><rect width="40" height="20"/><text x="2" y="28">{FOREIGN}</text></svg>'
    )
    assert html_review_reasons(chart) == [] and "afm_mismatch" in findings(chart, "report-2026-09.html", HTML)


CSS_STRINGS = {
    "list marker": f'<style>li{{list-style-type:"{FOREIGN} "}}</style><ul><li>i</li></ul>',
    "quotation marks": f'<style>q{{quotes:"{FOREIGN} " ""}}</style><q>i</q>',
    "counter style": f'<style>@counter-style s{{system:cyclic;symbols:"{FOREIGN}"}}ol{{list-style:s}}</style><ol><li>i</li></ol>',
    "marker through a variable": f"<ul style='--m:\"{FOREIGN}\";list-style-type:var(--m)'><li>i</li></ul>",
    "cut text": f"<p style='overflow:hidden;white-space:nowrap;width:1em;text-overflow:\"{FOREIGN}\"'>iiiiii</p>",
    "attribute drawn by style": f'<ul data-m="{FOREIGN}" style="list-style-type:attr(data-m type(<string>))"><li>i</li></ul>',
    "prefixed emphasis marks": f"<p style='-webkit-text-emphasis:\"{FOREIGN}\"'>i</p>",
    "prefixed emphasis style": f'<style>p{{-webkit-text-emphasis-style:"{FOREIGN}"}}</style><p>i</p>',
    "prefixed hyphen": f"<p style='-webkit-hyphenate-character:\"{FOREIGN}\";hyphens:auto'>iiiiii</p>",
}


@pytest.mark.parametrize("what", CSS_STRINGS)
def test_text_drawn_by_css_needs_a_rendered_review(what):
    assert "css_generated_text" in html_review_reasons(html(CSS_STRINGS[what]))


def test_ordinary_list_and_overflow_styles_need_no_review():
    plain = (
        "<style>ul{list-style:none} li{list-style-type:disc} p{text-overflow:ellipsis;quotes:auto}</style>"
    )
    assert html_review_reasons(html(plain + '<ul><li>i</li></ul><ol type="a"><li>i</li></ol>')) == []


SCRIPTED = f"<!doctype html><html><body><h1>{GOOD}</h1><script>document.body.dataset.ready='1'</script></body></html>"
FRAMED = {"Sec-Fetch-Dest": "iframe", "Sec-Fetch-Site": "same-origin", "Sec-Fetch-Mode": "navigate"}


def page(cast, **fields):
    return stored(cast.A, "dashboard.html", SCRIPTED.encode(), **{"right": "reports", **fields})


def policy(cast, who, document, headers=FRAMED):
    response = cast.client(who).get(cast.page(cast.A, f"documents/{document.id}/view/"), headers=headers)
    assert response.status_code == 200, response.content[:300]
    return response["Content-Security-Policy"]


def test_an_approved_report_runs_its_scripts_only_inside_the_locked_frame(cast):
    rules = policy(cast, "owner_a", page(cast, source="api", published=True, scripts_approved=True))
    assert rules.startswith("sandbox allow-scripts;")
    for closed in (
        "connect-src 'none'",
        "form-action 'none'",
        "frame-src 'none'",
        "base-uri 'none'",
        "frame-ancestors 'self'",
        "default-src 'none'",
    ):
        assert closed in rules


def test_the_office_reviews_its_own_page_with_its_scripts_before_publication(cast):
    unpublished = page(cast, source="api")
    assert "allow-scripts" in policy(cast, "admin", unpublished)
    assert "allow-scripts" in policy(cast, "clerk", unpublished)
    assert opened(cast, unpublished.id, "owner_a").status_code == 404


def test_a_clients_upload_never_runs_scripts_even_for_the_office(cast):
    upload_page = page(cast, source="client", right="documents", uploaded_by=cast.owner_a)
    for who in ("admin", "owner_a"):
        rules = policy(cast, who, upload_page)
        assert rules.startswith("sandbox; default-src 'none'; script-src 'none';")


def test_a_published_page_nobody_approved_does_not_run_scripts_for_the_client(cast):
    rules = policy(cast, "owner_a", page(cast, source="api", published=True))
    assert "allow-scripts" not in rules and "script-src 'none'" in rules


def test_an_html_page_is_never_handed_out_as_a_download(cast):
    approved = page(cast, source="api", published=True, scripts_approved=True)
    response = opened(cast, approved.id, what="download")
    assert (response.status_code, response.json()["error"]) == (409, "active_html_not_exportable")


@pytest.mark.parametrize(
    "headers",
    [{"Sec-Fetch-Dest": "document", "Sec-Fetch-Site": "none", "Sec-Fetch-Mode": "navigate"}, {}],
    ids=["opened as a page", "no fetch metadata"],
)
def test_an_approved_page_opened_on_its_own_does_not_run_scripts(cast, headers):
    approved = page(cast, source="api", published=True, scripts_approved=True)
    response = cast.client("owner_a").get(
        cast.page(cast.A, f"documents/{approved.id}/view/"), headers=headers
    )
    if response.status_code in (301, 302, 303, 307, 308):
        return  # sent to the reader page instead: also a fix
    assert response.status_code == 200
    assert "allow-scripts" not in response["Content-Security-Policy"]


def test_an_active_report_waits_for_a_person_who_looked_at_it(cast, jobs, monkeypatch):
    office = Office(cast, jobs, monkeypatch, auto=True)
    submission = office.through(SCRIPTED.encode(), "dashboard-2026-09.html")
    assert submission.status == "ready"  # both checks passed, yet nothing published
    assert submission.script_checks["review_required"] == ["active_script"]
    assert rows(cast.A, OfficeAlert, kind="publication_review", subject_id=submission.id)
    approve = cast.page(cast.A, f"office/publish/{submission.id}/approve/")
    admin = cast.client("admin")
    for unreviewed in (
        {"version": 1, "note": "κοίταξα"},
        {"version": 1, "rendered_review": True, "note": " "},
    ):
        refused = admin.post(approve, unreviewed, content_type="application/json", headers=JSON)
        assert (refused.status_code, refused.json()["error"]) == (409, "rendered_review_required")
    done = admin.post(
        approve,
        {"version": 1, "rendered_review": True, "note": "Έλεγξα την εμφάνιση."},
        content_type="application/json",
        headers=JSON,
    )
    assert done.status_code == 200, done.content
    document = rows(cast.A, Document, id=submission.document_id)[0]
    assert document.published and document.scripts_approved
    assert "allow-scripts" in policy(cast, "owner_a", document)


def test_a_pdf_with_forms_actions_or_drawn_notes_needs_a_rendered_review():
    widget = annotated(annotation("/Widget", T=TextStringObject("synthetic")))
    script = pdf(
        root={
            "/OpenAction": DictionaryObject(
                {
                    NameObject("/S"): NameObject("/JavaScript"),
                    NameObject("/JS"): TextStringObject("app.alert(1)"),
                }
            )
        }
    )
    drawn_link = annotated(annotation("/Link", AP=DictionaryObject()))
    plain_link = annotated(
        annotation(
            "/Link",
            A=DictionaryObject(
                {
                    NameObject("/S"): NameObject("/URI"),
                    NameObject("/URI"): TextStringObject("https://example.test/"),
                }
            ),
        )
    )
    assert pdf_review_reasons(widget) == ["pdf_form"]
    assert pdf_review_reasons(script) == ["pdf_actions"]
    assert pdf_review_reasons(drawn_link) == ["pdf_annotations"]
    assert pdf_review_reasons(plain_link) == []


# FILE-07: a late result cannot bring back an older file; titles are the approved version's ------------------------


def test_an_older_report_checked_last_does_not_replace_the_newer(cast, jobs, monkeypatch):
    office = Office(cast, jobs, monkeypatch, auto=True)
    older = office.send(f"{GOOD}\nπρώτη έκδοση".encode(), source_ref="synthetic-monthly")
    newer = office.send(f"{GOOD}\nδιορθωμένη έκδοση".encode(), source_ref="synthetic-monthly")
    given(office.submission(older).created_at < office.submission(newer).created_at, "received in this order")
    jobs.waiting.reverse()  # the newer file is scanned, and so checked, first
    office.scan()
    office.check()
    assert office.submission(newer).status == "published"
    office.check()
    assert office.submission(older).status == "superseded"
    [current] = rows(cast.A, Version, status="published")
    assert current.document_id == office.submission(newer).document_id
    assert len(rows(cast.A, Version)) == 1


def test_the_client_sees_the_approved_versions_title_not_a_rejected_one(cast, jobs, monkeypatch):
    office = Office(cast, jobs, monkeypatch, auto=True)
    rejected = office.through(
        f"{GOOD}\n{FOREIGN}".encode(), title="Λάθος τίτλος Α", source_ref="synthetic-monthly"
    )
    assert rejected.status == "exception"
    approved = office.through(
        f"{GOOD}\nσωστό αρχείο".encode(), title="Σωστός τίτλος Β", source_ref="synthetic-monthly"
    )
    assert approved.status == "published"
    for path in (f"numbers/{approved.version_id}/", "numbers/"):
        shown = cast.client("owner_a").get(cast.page(cast.A, path)).content.decode()
        assert "Σωστός τίτλος Β" in shown and "Λάθος τίτλος Α" not in shown, path
    # The first page names no report (its numbers and the calendar): the rejected one least of all.
    assert "Λάθος τίτλος Α" not in cast.client("owner_a").get(cast.page(cast.A, "")).content.decode()


def test_the_approval_page_shows_the_title_that_will_be_published(cast, jobs, monkeypatch):
    office = Office(cast, jobs, monkeypatch)
    office.through(f"{GOOD}\n{FOREIGN}".encode(), title="Λάθος τίτλος Α", source_ref="synthetic-monthly")
    corrected = office.through(
        f"{GOOD}\nσωστό αρχείο".encode(), title="Σωστός τίτλος Β", source_ref="synthetic-monthly"
    )
    given(corrected.status == "ready", "the corrected report waits for approval")
    shown = cast.client("admin").get(cast.page(cast.A, f"office/publish/{corrected.id}/")).content.decode()
    assert "Σωστός τίτλος Β" in shown


def test_a_scan_stopped_for_good_and_words_cleared_reach_an_open_conversation(cast):
    """A file whose scan stopped for good read as being checked, in the conversation and its poll alike.
    Words cleared from the server stayed on an open conversation, its poll answering "unchanged"."""
    from apps.documents.models import Document
    from apps.documents.services import SCAN_STOPPED
    from apps.messaging.models import Message
    from django.utils import timezone

    document_id = upload(cast, "invoice-2026-09.txt", GOOD.encode()).json()["id"]
    feed = cast.client("owner_a").get(cast.page(cast.A, "api/messages/"), headers=JSON).json()["state"]
    with tenant_context(cast.A.id):
        Document.objects.filter(id=document_id).update(scan_detail=SCAN_STOPPED)
    polled = (
        cast.client("owner_a").get(cast.page(cast.A, "api/messages/"), {"state": feed}, headers=JSON).json()
    )
    assert not polled.get("unchanged") and "Ο έλεγχος ιών σταμάτησε" in polled["messages"][-1]["html"]
    assert "Ο έλεγχος ιών σταμάτησε" in screen(cast, "owner_a", "messages/").content.decode()
    with tenant_context(cast.A.id):
        Message.objects.filter(document_id=document_id).update(purged_at=timezone.now())
    again = (
        cast.client("owner_a")
        .get(cast.page(cast.A, "api/messages/"), {"state": polled["state"]}, headers=JSON)
        .json()
    )
    assert not again.get("unchanged") and "Έμεινε 30 ημέρες" in again["messages"][-1]["html"]


def test_a_retried_ai_check_reads_the_files_name_as_the_first_did(cast, jobs, monkeypatch):
    """The office's retry of a stopped check sent no file name, where the AFM and the period may be."""
    import json
    from apps.ai_jobs.models import AIJob
    from apps.publishing.services import requeue_check
    from apps.publishing.models import Submission
    from core.runtime import decrypt_text

    office = Office(cast, jobs, monkeypatch)
    submission_id = office.send(f"{GOOD}\nΣυνθετική μηνιαία αναφορά.".encode(), title="SYNTHETIC")
    office.scan()

    def payload(job):
        return json.loads(decrypt_text(job.input_enc, "ai-input", job.business_id, job.id))

    with tenant_context(cast.A.id):
        [first] = AIJob.objects.filter(kind="publication_check")
        AIJob.objects.filter(id=first.id).update(status="failed")
        again = requeue_check(Submission.objects.get(id=submission_id))
        assert payload(again) == payload(first) and payload(again)["file_name"]


def test_the_scanner_speaks_clamavs_own_protocol():
    """ClamAV is spoken to directly (the `clamd` package, last released in 2014, went): the verdicts
    of a clamd that answers PING, VERSION and INSTREAM, a file bigger than one chunk included."""
    import io
    from tests.e2e.stack import ClamdStandIn

    server = ClamdStandIn()  # serves from its own thread
    try:
        scanner = RealScanner("127.0.0.1", server.server_address[1], timeout=10)
        assert scanner.ping() == "PONG" and scanner.version().startswith("ClamAV")
        assert scanner.instream(io.BytesIO(b"SYNTHETIC clean " * 10000)) == {"stream": ("OK", None)}
        assert scanner.instream(io.BytesIO(b"x" * 70000 + MALWARE_MARKER)) == {
            "stream": ("FOUND", "Synthetic.Test.Signature")
        }
    finally:
        server.shutdown()
        server.thread.join(5)
        server.server_close()


@pytest.mark.skipif(
    not (__import__("shutil").which("tesseract") and __import__("shutil").which("pdftoppm")),
    reason="OCR tools live in the server image (deploy/Dockerfile)",
)
def test_ocr_reads_a_report_printed_as_a_picture(tmp_path):
    import subprocess
    from apps.publishing.extraction import ocr_read, pdf_scanned, scanned_text
    from tests.support.content import pictured_pdf

    # A report with words, drawn by the server's own tool and put back into a PDF as one picture.
    (tmp_path / "words.pdf").write_bytes(
        pdf(("AFM 094000001 period 2026-09 SYNTHETIC REPORT OF THE MONTH TOTAL 1234",))
    )
    subprocess.run(
        ["pdftoppm", "-gray", "-r", "150", "-singlefile", "words.pdf", "page"], cwd=tmp_path, check=True
    )
    _magic, size, _white, pixels = (tmp_path / "page.pgm").read_bytes().split(b"\n", 3)
    raw = pictured_pdf(pixels=pixels, size=tuple(map(int, size.split())))
    assert pdf_scanned(raw)
    text, words = scanned_text(raw)
    assert ocr_read(words) and words in text


def test_non_pdf_approval_shows_download_link_and_published_page_shows_review_note(cast, jobs, monkeypatch):
    """A non-PDF deliverable held for human review gets a direct download link instead of
    an unusable sandboxed iframe (HTML keeps its sandbox), and the approval note is displayed back to the office."""
    from apps.publishing.models import Submission

    office = Office(cast, jobs, monkeypatch)
    # Word document with an embedded unsupported amount triggers review_required on a non-PDF file.
    raw = word(f"<w:p><w:r><w:t>{GOOD} Σύνολο 100,00 EUR</w:t></w:r></w:p>")
    submission_id = office.send(
        raw,
        name="report-2026-09.docx",
        title="SYNTHETIC Word 999.999,00 EUR",
        period="2026-09",
    )
    office.scan()
    office.check()
    with tenant_context(cast.A.id):
        sub = Submission.objects.select_related("document").get(id=submission_id)
        assert sub.status == "ready" and sub.review_required
    page = screen(cast, "admin", f"office/publish/{submission_id}/").content.decode()
    assert f"/b/{cast.A.id}/documents/{sub.document_id}/download/" in page
    assert "<iframe" not in page

    # Approve with the mandatory review note, then verify the office sees the note on the publication page.
    note_text = "SYNTHETIC ελέγχθηκαν όλα τα ποσά του εγγράφου"
    approved = post(
        cast,
        "admin",
        f"office/publish/{submission_id}/approve/",
        {"rendered_review": "true", "note": note_text},
    )
    assert approved.status_code == 200, approved.content
    after = screen(cast, "admin", f"office/publish/{submission_id}/").content.decode()
    assert note_text in after

    # HTML report still renders inside sandbox="allow-scripts" with no allow-downloads.
    html_raw = f"<html><body><p>{GOOD}</p><script>console.log(1)</script></body></html>".encode()
    html_sub_id = office.send(html_raw, name="report-2026-09.html", title="SYNTHETIC HTML")
    office.scan()
    office.check()
    html_page = screen(cast, "admin", f"office/publish/{html_sub_id}/").content.decode()
    assert 'sandbox="allow-scripts"' in html_page and "allow-downloads" not in html_page
    assert "/download/" not in html_page

    # A text file a browser draws keeps its frame, with the link beside it.
    text_sub_id = office.send(f"{GOOD}\nSYNTHETIC".encode(), title="SYNTHETIC text 999.999,00 EUR")
    office.scan()
    office.check()
    text_page = screen(cast, "admin", f"office/publish/{text_sub_id}/").content.decode()
    with tenant_context(cast.A.id):
        text_document = Submission.objects.get(id=text_sub_id).document_id
    assert "<iframe" in text_page and f"/b/{cast.A.id}/documents/{text_document}/download/" in text_page

    # A report published by itself has the system's own line where a person's note would be: no one's approval,
    # and never shown as one.
    by_itself = Office(cast, jobs, monkeypatch, auto=True).through(f"{GOOD}\nSYNTHETIC by itself".encode())
    assert by_itself.status == "published" and by_itself.version.publisher_id is None
    own_page = screen(cast, "admin", f"office/publish/{by_itself.id}/").content.decode()
    assert "Σημείωση έγκρισης" not in own_page and "Pre-approved" not in own_page


def test_ai_publication_check_failure_alerts_and_notifies_immediately_and_sweep_skips_handled(
    cast, jobs, monkeypatch
):
    """AI publication check failure immediately raises an office alert with reason codes
    and notifies the office (instead of waiting for sweep), and sweep's scan_for_alerts excludes handled exceptions.
    The codes say what the AI read: another AFM only when it read one, never the scripted check's words about the
    file's name."""
    from core.templatetags.labels import reasons_label
    from apps.audit.services import lock_audit_chain
    from apps.businesses.models import OfficeAlert
    from apps.businesses.services import scan_for_alerts
    from apps.notifications.models import Notification
    from apps.publishing.models import Submission
    from apps.publishing.services import apply_check

    office = Office(cast, jobs, monkeypatch)
    submission_id = office.send(f"{GOOD}\nSYNTHETIC μηνιαία αναφορά.".encode(), title="SYNTHETIC")
    office.scan()
    with tenant_context(cast.A.id):
        lock_audit_chain()
        sub = Submission.objects.select_related("document").get(id=submission_id)
        apply_check(
            sub.id,
            {
                "confirmed": False,
                "afm": "094000002",
                "period": "2026-09",
                "source_sha256": sub.document.sha256,
                "envelope_confirmed": False,
                "envelope_sha256": sub.script_checks.get("envelope_sha256"),
                "conflicts": ["wrong_client"],
            },
        )
        alert = OfficeAlert.objects.get(kind="publication_exception", subject_id=sub.id)
        assert alert.detail == "ai_conflicts,ai_afm_mismatch,ai_words_unconfirmed"
        assert Notification.objects.filter(event_key=f"publication-exception:{sub.id}").exists()
        # Sweep finds no new alerts to raise for the already-alerted exception (X9 SQL exclusion).
        assert scan_for_alerts() == []
    # The AI found no AFM and no period: the alert says it did not confirm the file, not that the file writes
    # another AFM or that its name writes another period.
    nothing_id = office.send(f"{GOOD}\nSYNTHETIC δεύτερη αναφορά.".encode(), title="SYNTHETIC")
    office.scan()
    with tenant_context(cast.A.id):
        lock_audit_chain()
        sub = Submission.objects.select_related("document").get(id=nothing_id)
        apply_check(
            sub.id,
            {
                "confirmed": False,
                "afm": "",
                "period": "",
                "source_sha256": sub.document.sha256,
                "envelope_confirmed": True,
                "envelope_sha256": sub.script_checks.get("envelope_sha256"),
                "conflicts": [],
            },
        )
        alert = OfficeAlert.objects.get(kind="publication_exception", subject_id=sub.id)
        assert alert.detail == "ai_unconfirmed"
        said = reasons_label(alert.detail)
        assert "άλλον ΑΦΜ" not in said and "όνομα του αρχείου" not in said and "ai_" not in said


def test_prepare_scan_and_extract_text_parse_a_pdf_and_mapped_workbook_once(monkeypatch):
    """Bucket 2 (reports): a PDF is parsed by PdfReader once in prepare_scan (down from 4) and once in extract_text
    (down from 2), and a mapped XLSX reuses the formula workbook pass instead of reopening it for parse_export."""
    import hashlib
    import io
    import zipfile
    import openpyxl
    import pypdf
    from types import SimpleNamespace
    from apps.publishing.extraction import extract_text
    from apps.publishing.services import prepare_scan

    pdf_raw = pdf([f"{GOOD} SYNTHETIC revenue 12345.67 EUR"])
    pdf_doc = SimpleNamespace(
        name="094000001_2026-09_report.pdf",
        mime=PDF,
        sha256=hashlib.sha256(pdf_raw).hexdigest(),
    )
    pdf_inputs = [
        {
            "id": "sub-pdf",
            "metadata": {"title": "SYNTHETIC", "source_ref": "r1", "period": "2026-09", "afm": "094000001"},
            "afm": "094000001",
            "period": "2026-09",
            "sha256": pdf_doc.sha256,
        }
    ]
    orig_pdf_init = pypdf.PdfReader.__init__
    pdf_opens = 0

    def counted_pdf(self, *args, **kwargs):
        nonlocal pdf_opens
        pdf_opens += 1
        return orig_pdf_init(self, *args, **kwargs)

    monkeypatch.setattr(pypdf.PdfReader, "__init__", counted_pdf)
    prepared = prepare_scan(pdf_doc, pdf_raw, pdf_inputs)
    assert not prepared["submissions"]["sub-pdf"]["error"], prepared
    assert pdf_opens == 1
    pdf_opens = 0
    assert "094000001" in extract_text(pdf_raw, PDF)
    assert pdf_opens == 1

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["afm", "period", "income", "expenses", "vat"])
    ws.append(["094000001", "2026-09", 12000, 8000, -1200])
    buf = io.BytesIO()
    wb.save(buf)
    xlsx_raw = buf.getvalue()
    xlsx_doc = SimpleNamespace(
        name="094000001_2026-09_figures.xlsx",
        mime=XLSX,
        sha256=hashlib.sha256(xlsx_raw).hexdigest(),
    )
    mapping = {
        "afm": "afm",
        "period": "period",
        "figures": {
            "income": {"column": "income", "explanation": "Income", "kind": "headline"},
            "expenses": {"column": "expenses", "explanation": "Expenses", "kind": "headline"},
            "vat": {"column": "vat", "explanation": "VAT", "kind": "vat", "unit": "EUR"},
        },
    }
    xlsx_inputs = [
        {
            "id": "sub-xlsx",
            "metadata": {
                "title": "SYNTHETIC",
                "source_ref": "x1",
                "period": "2026-09",
                "afm": "094000001",
                "mapping": mapping,
            },
            "afm": "094000001",
            "period": "2026-09",
            "sha256": xlsx_doc.sha256,
        }
    ]
    orig_load = openpyxl.load_workbook
    orig_zip = zipfile.ZipFile.__init__
    wb_opens = 0
    zip_opens = 0

    def counted_load(*args, **kwargs):
        nonlocal wb_opens
        wb_opens += 1
        return orig_load(*args, **kwargs)

    def counted_zip(self, *args, **kwargs):
        nonlocal zip_opens
        zip_opens += 1
        return orig_zip(self, *args, **kwargs)

    monkeypatch.setattr(openpyxl, "load_workbook", counted_load)
    monkeypatch.setattr(zipfile.ZipFile, "__init__", counted_zip)
    prepared = prepare_scan(xlsx_doc, xlsx_raw, xlsx_inputs)
    assert not prepared["submissions"]["sub-xlsx"]["error"], prepared
    assert prepared["submissions"]["sub-xlsx"]["figures"]["vat"]["value"] == "-1200"
    assert wb_opens == 2
    assert zip_opens <= 6


def test_prepare_scan_only_defaults_to_the_first_sheet_when_the_selector_is_omitted():
    from types import SimpleNamespace
    from apps.numbers.importers import parse_export
    from apps.publishing.services import prepare_scan

    afm, period = "094000001", "2026-09"

    def build(book):
        for ws, vat in ((book.active, 1200.75), (book.create_sheet("Final"), -1200.75)):
            ws.append(["afm", "period", "vat"])
            ws.append([afm, period, vat])

    raw = xlsx(build)
    doc = SimpleNamespace(name=f"{afm}_{period}_figures.xlsx", mime=XLSX, sha256=sha(raw))
    mapping = {
        "afm": "afm",
        "period": "period",
        "figures": {"vat": {"column": "vat", "explanation": "VAT", "kind": "vat"}},
    }

    def scan(columns):
        submission = {
            "id": "vat",
            "metadata": {"mapping": columns},
            "afm": afm,
            "period": period,
            "sha256": doc.sha256,
        }
        return prepare_scan(doc, raw, [submission])["submissions"]["vat"]

    for columns, expected in ((mapping, "1200.75"), ({**mapping, "sheet": "Final"}, "-1200.75")):
        entry = scan(columns)
        assert not entry["error"] and not entry["errors"], entry
        assert entry["figures"] == parse_export(raw, "xlsx", columns, afm, period)
        assert entry["figures"]["vat"]["value"] == expected

    for selector in ("Absent", "", False, 0, [], {}, None):
        columns = {**mapping, "sheet": selector}
        with pytest.raises(KeyError):
            parse_export(raw, "xlsx", columns, afm, period)
        entry = scan(columns)
        assert entry["error"] == "extraction_or_integrity_failed" and entry["figures"] is None, selector


def test_workbook_closes_if_opening_the_stored_values_fails(monkeypatch):
    from unittest.mock import Mock
    import openpyxl
    from apps.publishing.extraction import workbook_text

    book = Mock()
    monkeypatch.setattr(openpyxl, "load_workbook", Mock(side_effect=[book, ValueError("stored values")]))
    with pytest.raises(ValueError, match="stored values"):
        workbook_text(b"synthetic")
    book.close.assert_called_once_with()


def test_ocr_enforces_a_shared_total_time_budget_without_silent_truncation(monkeypatch):
    """Bucket 2 (reports): OCR shares one wall-clock budget across rendering and all pages; if the budget expires
    mid-document it returns empty text (forcing human review) rather than silently truncating later pages."""
    import shutil
    import subprocess
    from pathlib import Path
    from types import SimpleNamespace
    from apps.publishing import extraction

    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(extraction, "OCR_SECONDS", 10)
    monkeypatch.setattr(extraction, "OCR_TOTAL_SECONDS", 16)
    clock = iter([100.0, 102.0, 111.0, 117.0])
    monkeypatch.setattr(extraction, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    seen_timeouts = []

    def fake_run(cmd, **kwargs):
        seen_timeouts.append((cmd[0], kwargs["timeout"]))
        if cmd[0] == "pdftoppm":
            prefix = Path(cmd[-1])
            for page in range(1, 4):
                (prefix.parent / f"page-{page:02}.png").write_bytes(b"page")
            return SimpleNamespace(stdout=b"")
        return SimpleNamespace(stdout=b"SYNTHETIC page words")

    monkeypatch.setattr(subprocess, "run", fake_run)
    # Page 1 gets the step cap, page 2 only the remaining time. Page 3 expires before it starts.
    with diagnostics(extraction.__name__) as lines:
        assert extraction.ocr_text(b"%PDF-1.4") == ""
    assert seen_timeouts == [("pdftoppm", 10), ("tesseract", 10), ("tesseract", 5.0)]
    assert lines == ["ocr_budget_exhausted"]


def test_ocr_subprocess_timeout_logs_only_the_budget_warning(monkeypatch):
    import subprocess
    from apps.publishing import extraction

    def timed_out(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"], output=b"SYNTHETIC page words")

    monkeypatch.setattr(extraction.shutil, "which", lambda name: name)
    monkeypatch.setattr(subprocess, "run", timed_out)
    with diagnostics(extraction.__name__) as lines:
        assert extraction.ocr_text(b"%PDF-1.4") == ""
    assert lines == ["ocr_budget_exhausted"]
