"""CAPACITY-01..04: what a large file costs the web process, and what happens when there is no room for one more.

01  The envelope is byte for byte what it was, and what was stored before still opens: only the copies changed.
02  Sealing, opening, staging an upload, reading an object and building a ZIP hold the multiples of a file's size that
    the budget counts on (config/settings.py FILE_MEMORY_BUDGET, core/capacity.py), measured here with tracemalloc.
03  A file at the size limit goes in and comes back the same.
04  With the file budget spent, a large upload, download or ZIP waits and is then answered 503 with Retry-After and
    words in Greek; small requests go on; a finished request gives its share back."""

import hashlib
import io
import json
import os
import threading
import tracemalloc
import zipfile
import pytest
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from django.core.files.uploadedfile import SimpleUploadedFile, TemporaryUploadedFile
from django.test import Client
from core import capacity
from core.crypto import Envelope, b64encode, canonical
from core.errors import DomainError
from core.tenancy import tenant_context
from core.validation import check_utf8, detect_type
from apps.documents import services, storage
from apps.documents.models import Document
from tests.support import world
from tests.support.acts import post
from tests.support.ceremony import JSON
from tests.support.content import report, stored

MB = 1024 * 1024
KEYS = {"v1": b64encode(bytes(range(32))), "old": b64encode(bytes(range(32, 64)))}
NONCES = [
    bytes(range(12)),
    b":" * 12,
    b"TMD2:v1:::::",
]  # colons in a nonce must not move where the payload starts


def envelope_before(key, kid, nonce, data, purpose, business, object_id):
    """seal() as it was written before this change."""
    return (
        b"TMD2:"
        + kid.encode()
        + b":"
        + nonce
        + AESGCM(key).encrypt(nonce, data, canonical([purpose, business, object_id]))
    )


def open_before(keys, data, purpose, business, object_id):
    """open() as it was written before this change."""
    marker, kid, payload = bytes(data).split(b":", 2)
    if marker != b"TMD2" or kid.decode() not in keys or len(payload) < 28:
        raise ValueError("Unsupported encrypted object")
    return AESGCM(keys[kid.decode()]).decrypt(
        payload[:12], payload[12:], canonical([purpose, str(business), str(object_id)])
    )


def peak(work):
    """What `work` allocated at its worst, in bytes, beyond what was there before it; and what it returned."""
    tracemalloc.start()
    try:
        result = work()
        return tracemalloc.get_traced_memory()[1], result
    finally:
        tracemalloc.stop()


# CAPACITY-01: the same envelope -----------------------------------------------------------------------------------


@pytest.mark.parametrize("nonce", NONCES, ids=["plain", "colons", "marker-like"])
@pytest.mark.parametrize("size", [0, 1, 15, 16, 17, 4097, MB + 3])
def test_a_sealed_envelope_is_byte_for_byte_what_it_was(monkeypatch, nonce, size):
    envelope = Envelope(KEYS, "v1")
    data = os.urandom(size)
    monkeypatch.setattr("core.crypto.secrets.token_bytes", lambda n: nonce)
    sealed = envelope.seal(data, "document", "business", "object")
    assert type(sealed) is bytes
    assert sealed == envelope_before(envelope.keys["v1"], "v1", nonce, data, "document", "business", "object")
    assert envelope.open(sealed, "document", "business", "object") == data
    assert (
        open_before(envelope.keys, sealed, "document", "business", "object") == data
    )  # an older release reads it


def test_what_an_earlier_key_sealed_still_opens():
    data = b"SYNTHETIC stored before the rotation"
    old = Envelope({"old": KEYS["old"]}, "old").seal(data, "document", "b", "o")
    now = Envelope(KEYS, "v1")
    assert now.open(old, "document", "b", "o") == data
    assert (
        now.open(memoryview(old), "document", "b", "o") == data
    )  # as the database hands a stored field over


def refusal(work):
    try:
        work()
    except Exception as error:
        return type(error)
    return None


BROKEN = {
    "no marker": b"synthetic",
    "one colon": b"TMD2:v1",
    "other marker": b"TMD1:v1:" + bytes(40),
    "unknown key": b"TMD2:v9:" + bytes(40),
    "short": b"TMD2:v1:" + bytes(27),
    "empty": b"",
    "key not text": b"TMD2:\xff:" + bytes(40),
    "not sealed by us": b"TMD2:v1:" + bytes(40),
}


@pytest.mark.parametrize("case", BROKEN)
def test_a_broken_envelope_is_refused_as_before(case):
    envelope = Envelope(KEYS, "v1")
    now = refusal(lambda: envelope.open(BROKEN[case], "document", "b", "o"))
    assert now is not None and now is refusal(
        lambda: open_before(envelope.keys, BROKEN[case], "document", "b", "o")
    )


def test_an_envelope_opens_only_as_what_it_was_sealed_for():
    envelope = Envelope(KEYS, "v1")
    sealed = envelope.seal(b"SYNTHETIC", "document", "business", "object")
    for purpose, business, object_id in [
        ("message", "business", "object"),
        ("document", "other", "object"),
        ("document", "business", "other"),
    ]:
        with pytest.raises(InvalidTag):
            envelope.open(sealed, purpose, business, object_id)
    with pytest.raises(InvalidTag):
        envelope.open(sealed[:-1] + bytes([sealed[-1] ^ 1]), "document", "business", "object")


# CAPACITY-02: the copies --------------------------------------------------------------------------------------------

SIZE = 8 * MB


def test_sealing_and_opening_cost_the_file_once_more():
    envelope = Envelope(KEYS, "v1")
    data = os.urandom(SIZE)
    sealing, sealed = peak(lambda: envelope.seal(data, "document", "b", "o"))
    opening, opened = peak(lambda: envelope.open(sealed, "document", "b", "o"))
    assert opened == data
    assert sealing < 1.1 * SIZE, (
        sealing / SIZE
    )  # it was 2x: the ciphertext, then the ciphertext behind its head
    assert opening < 1.1 * SIZE, (
        opening / SIZE
    )  # it was 3x: the payload, the payload without its nonce, the result


def spooled(raw, name="synthetic.pdf"):
    """An upload as Django keeps one above FILE_UPLOAD_MAX_MEMORY_SIZE: in a temporary file."""
    upload = TemporaryUploadedFile(name, "application/octet-stream", len(raw), None)
    upload.write(raw)
    upload.seek(0)
    return upload


def test_staging_an_upload_holds_twice_its_size_beside_the_temporary_file(cast, tmp_path):
    raw = b"%PDF-" + os.urandom(SIZE - 5)
    upload = spooled(raw)
    try:
        held, staged = peak(lambda: storage.stage_upload(upload, cast.A.id))
    finally:
        upload.close()
    # Its pieces and their joined copy, then the plain bytes and the envelope: 2x, and 3x with the temporary file. It
    # was 4x (the pieces, the joined copy, the ciphertext, the envelope) and 5x with the file.
    assert held < 2.2 * SIZE, held / SIZE
    assert (staged.size, staged.sha256, staged.mime) == (
        SIZE,
        hashlib.sha256(raw).hexdigest(),
        "application/pdf",
    )
    [kept] = [p for p in (tmp_path / "ciphertext").rglob("*") if p.is_file()]
    sealed = kept.read_bytes()
    assert len(sealed) == len(b"TMD2:v1:") + 12 + SIZE + 16 and raw[:64] not in sealed
    from core.runtime import crypto

    assert open_before(crypto().keys, sealed, "document", staged.business_id, staged.document_id) == raw


def test_reading_an_object_holds_twice_its_size(cast, settings):
    raw = b"%PDF-" + os.urandom(SIZE - 5)
    document = stored(cast.A, "synthetic.pdf", raw)
    # A local file is read into a buffer as large as the limit, most of it never touched; storage in production hands
    # over what the object holds. With the limit at this file's size the two measure alike.
    settings.MAX_UPLOAD_BYTES = SIZE
    held, read = peak(lambda: storage.read_object(document))
    assert read == raw
    assert held < 2.2 * SIZE, held / SIZE  # the envelope and the plain bytes; it was 4x


def test_a_zip_holds_its_files_together_and_the_largest_once_more(cast, settings):
    files = [
        os.urandom(4 * MB),
        os.urandom(2 * MB),
        os.urandom(4 * MB),
    ]  # nothing here compresses, as a PDF or a photo
    documents = [stored(cast.A, f"synthetic-{n}.pdf", b"%PDF-" + raw[5:]) for n, raw in enumerate(files)]
    settings.MAX_UPLOAD_BYTES = 4 * MB  # as in the test above
    together, largest = sum(d.size for d in documents), max(d.size for d in documents)
    held, archive = peak(lambda: services.bank_pack_build(documents))
    # The ZIP's buffer is asked for an eighth ahead of what is written, and a megabyte at a time is compressed. It was
    # the files together plus about three times the largest: the file, and nearly twice that while it was compressed.
    assert held < 1.125 * together + largest + 2 * MB, held / MB
    with zipfile.ZipFile(io.BytesIO(archive)) as packed:
        assert packed.testzip() is None
        assert [packed.read(f"synthetic-{n}.pdf") for n in range(3)] == [
            storage.read_object(d) for d in documents
        ]
        listed = json.loads(packed.read("manifest.json"))
        assert [item["sha256"] for item in listed] == [d.sha256 for d in documents]
        entry = packed.getinfo("synthetic-0.pdf")
        assert (
            entry.compress_type == zipfile.ZIP_DEFLATED
            and entry.external_attr == 0o600 << 16
            and entry.date_time[0] > 2000
        )


TEXTS = {
    "plain": b"synthetic,1\n",
    "greek": "ΣΥΝΘΕΤΙΚΟ,1\n".encode(),
    "with its mark": b"\xef\xbb\xbf" + "α".encode(),
    "only the mark": b"\xef\xbb\xbf",
    "empty": b"",
    "four bytes": "😀".encode() * 3,
    "split at a megabyte": b"x" * (MB - 1) + "α".encode() + b"y",
    "split inside four bytes": b"x" * (MB - 2) + "😀".encode(),
    "bad byte": b"synthetic \xff",
    "bad byte late": b"x" * (MB + 5) + b"\xc3\x28",
    "cut short": "α".encode()[:1],
    "cut short at a megabyte": b"x" * (MB - 1) + "α".encode()[:1],
    "utf-16": "ΣΥΝΘΕΤΙΚΟ".encode("utf-16"),
    "surrogate": b"\xed\xa0\x80",
    "overlong": b"\xc0\xaf",
}


@pytest.mark.parametrize("case", TEXTS)
def test_text_is_checked_as_utf8_exactly_as_decoding_it_whole_does(case):
    data = TEXTS[case]
    assert refusal(lambda: check_utf8(data)) is refusal(lambda: data.decode("utf-8-sig"))


def test_a_large_text_file_is_checked_without_a_copy_of_it(cast):
    raw = ("😀,ΣΥΝΘΕΤΙΚΟ\n".encode() + b"1,2\n" * (SIZE // 4))[:SIZE]
    held, mime = peak(lambda: detect_type("synthetic.csv", raw))
    assert mime == "text/csv"
    assert held < 8 * MB, (
        held / MB
    )  # a megabyte at a time, at most four in memory each; whole, it was 32 MB here


# CAPACITY-03: the size limit still works
# ------------------------------------------------------------------------------


def test_a_file_at_the_size_limit_goes_in_and_comes_back_the_same(cast, settings, jobs):
    raw = b"%PDF-" + os.urandom(settings.MAX_UPLOAD_BYTES - 5)
    sent = cast.client("owner_a").post(
        cast.page(cast.A, "documents/upload/"),
        {"file": SimpleUploadedFile("synthetic-limit.pdf", raw)},
        headers=JSON,
    )
    assert sent.status_code == 201, sent.content
    assert capacity.BUDGET.used == 0
    with tenant_context(cast.A.id):
        document = Document.objects.get(id=sent.json()["id"])
        assert (document.size, document.sha256) == (len(raw), hashlib.sha256(raw).hexdigest())
        Document.objects.filter(id=document.id).update(
            scan_state="clean"
        )  # the scan is the files worker's (FILE-03)
    back = cast.client("owner_a").get(cast.page(cast.A, f"documents/{document.id}/download/"))
    assert back.status_code == 200 and back.content == raw
    assert capacity.BUDGET.used == 0


def test_a_file_over_the_size_limit_is_refused_and_nothing_is_stored(cast, settings, tmp_path):
    settings.MAX_UPLOAD_BYTES = 2 * MB
    over = cast.client("owner_a").post(
        cast.page(cast.A, "documents/upload/"),
        {"file": SimpleUploadedFile("synthetic.pdf", b"%PDF-" + bytes(2 * MB))},
        headers=JSON,
    )
    assert (over.status_code, over.json()["error"]) == (413, "upload_too_large")
    assert not [p for p in (tmp_path / "ciphertext").rglob("*") if p.is_file()]


# CAPACITY-04: the file budget
# -----------------------------------------------------------------------------------------


@pytest.fixture
def budget(settings, monkeypatch):
    """The budget of one process, empty, with nobody made to wait unless the test says so."""
    monkeypatch.setattr(capacity, "BUDGET", capacity.Budget())
    monkeypatch.setattr(capacity, "WAIT", 0)
    capacity.release()
    yield capacity.BUDGET
    capacity.release()


@pytest.fixture
def full(budget, settings):
    """Somebody else's large files hold all of it."""
    budget.take(settings.FILE_MEMORY_BUDGET)
    return budget


def busy(response):
    return (
        response.status_code == 503
        and response["Retry-After"] == str(capacity.RETRY_AFTER)
        and response["Cache-Control"] == "no-store"
    )


def large_upload(cast, who="owner_a"):
    return cast.client(who).post(
        cast.page(cast.A, "documents/upload/"),
        {"file": SimpleUploadedFile("synthetic.pdf", b"%PDF-" + bytes(2 * MB))},
        headers=JSON,
    )


def test_the_largest_requests_fit_the_budget_as_the_settings_say(settings, budget):
    limit = settings.FILE_MEMORY_BUDGET
    assert limit == 400 * MB
    for work in (
        lambda: capacity.for_upload(65 * MB),
        lambda: capacity.for_download(64 * MB),
        lambda: capacity.for_pack([64 * MB] * 4),
    ):
        work()
        assert 0 < budget.used <= limit  # none of them needs the "alone" rule
        capacity.release()
    capacity.for_upload(65 * MB)
    capacity.for_upload(65 * MB)  # two full uploads together
    assert budget.used == 390 * MB
    with pytest.raises(capacity.Busy):
        capacity.BUDGET.take(3 * 65 * MB)  # a third, on another thread, has no room
    capacity.release()
    assert budget.used == 0
    # /tmp (a tmpfs of 160 MB in the container) holds what the admitted uploads spool: a third of the budget at most.
    assert limit / 3 <= 160 * MB - 16 * MB


def test_a_megabyte_or_less_is_not_counted(full, settings):
    capacity.for_upload(MB)
    capacity.for_download(MB)
    capacity.for_pack([MB // 2, MB // 2])
    assert full.used == settings.FILE_MEMORY_BUDGET


def test_one_request_alone_goes_ahead_however_large(settings, budget):
    settings.FILE_MEMORY_BUDGET = 10 * MB
    capacity.for_pack([64 * MB] * 4)  # nothing else is running: it is not refused for ever
    capacity.for_download(2 * MB)  # and what it asks for next is its own
    assert budget.used == 324 * MB
    with pytest.raises(capacity.Busy):
        budget.take(1)  # anybody else waits
    capacity.release()


def test_a_large_upload_with_no_room_is_answered_503_before_its_body_is_read(cast, full, tmp_path):
    refused = large_upload(cast)
    assert busy(refused), (refused.status_code, refused.content)
    assert refused.json() == {"error": "server_busy", "message": capacity.BUSY}
    assert "Δοκιμάστε ξανά" in refused.json()["message"]
    assert not [p for p in (tmp_path / "ciphertext").rglob("*") if p.is_file()]
    with tenant_context(cast.A.id):
        assert not Document.objects.exists()
    full.give(full.used)
    assert large_upload(cast).status_code == 201  # the same press again, once there is room
    assert full.used == 0  # and its own share is back when it is answered


def test_the_refusal_comes_before_the_csrf_check_and_anything_else_reads_the_body(full):
    stranger = Client(enforce_csrf_checks=True)
    refused = stranger.post(
        "/b/00000000-0000-0000-0000-000000000000/documents/upload/",
        {"file": SimpleUploadedFile("synthetic.pdf", bytes(2 * MB))},
    )
    assert busy(refused) and refused.json()["error"] == "server_busy"


def test_small_requests_go_on_while_the_budget_is_spent(cast, full):
    document = stored(cast.A, "synthetic-small.pdf", b"%PDF-" + bytes(4096), published=True, source="staff")
    small = cast.client("owner_a").post(
        cast.page(cast.A, "documents/upload/"),
        {"file": SimpleUploadedFile("synthetic.pdf", b"%PDF-" + bytes(4096))},
        headers=JSON,
    )
    assert small.status_code == 201, small.content
    assert (
        cast.client("owner_a").get(cast.page(cast.A, f"documents/{document.id}/download/")).status_code == 200
    )
    assert post(cast, "owner_a", "documents/bank-pack/", {"ids": [str(document.id)]}).status_code == 200
    assert cast.client("owner_a").get(cast.page(cast.A, "api/messages/")).status_code == 200


@pytest.fixture
def large(cast):
    return stored(
        cast.A,
        "synthetic-large.pdf",
        b"%PDF-" + os.urandom(2 * MB),
        published=True,
        source="staff",
        kind="bank",
    )


READS = {
    "download": lambda cast, doc, accept: cast.client("owner_a").get(
        cast.page(cast.A, f"documents/{doc.id}/download/"), headers={"accept": accept}
    ),
    "view": lambda cast, doc, accept: cast.client("owner_a").get(
        cast.page(cast.A, f"documents/{doc.id}/view/"), headers={"accept": accept}
    ),
    "zip": lambda cast, doc, accept: cast.client("owner_a").post(
        cast.page(cast.A, "documents/bank-pack/"),
        {"ids": json.dumps([str(doc.id)])},
        headers={"accept": accept},
    ),
}


@pytest.mark.parametrize("read", READS)
def test_a_large_download_with_no_room_is_answered_503_in_words(cast, large, full, read):
    script = READS[read](cast, large, "application/json")
    assert busy(script) and script.json() == {"error": "server_busy", "message": capacity.BUSY}
    browser = READS[read](
        cast, large, "text/html,application/xhtml+xml,*/*;q=0.8"
    )  # a link or the ZIP button
    assert busy(browser) and browser["Content-Type"].startswith("text/html")
    shown = browser.content.decode()
    assert capacity.BUSY in shown and f'href="/b/{cast.A.id}/"' in shown and "server_busy" not in shown
    full.give(full.used)
    assert READS[read](cast, large, "application/json").status_code == 200
    assert full.used == 0


def test_a_download_refused_for_room_is_not_recorded_as_one(cast, large, full):
    from apps.audit.models import AuditEvent

    assert busy(READS["download"](cast, large, "application/json"))
    with tenant_context(cast.A.id):
        assert not AuditEvent.objects.filter(event__in=["document.download", "document.view"]).exists()


def test_the_offices_key_gets_the_same_answer(cast, budget, settings):
    from apps.businesses.assistant import issue_key

    version = report(cast.A, raw=b"%PDF-" + os.urandom(2 * MB), name="synthetic-report.pdf")
    _key, secret, _given = issue_key(
        cast.admin, cast.devices["admin"], "SYNTHETIC automation", ["content:read"], 30, ""
    )

    def read():
        return Client(REMOTE_ADDR=world.random_ip(), HTTP_AUTHORIZATION="Bearer " + secret).get(
            f"/api/office/clients/{world.AFM['A']}/files/{version.document_id}/"
        )

    budget.take(settings.FILE_MEMORY_BUDGET)
    refused = read()
    assert busy(refused) and refused.json()["error"] == "server_busy"
    budget.give(settings.FILE_MEMORY_BUDGET)
    assert read().status_code == 200 and budget.used == 0


def test_the_ai_worker_gets_the_same_answer_and_reads_the_file_on_its_next_try(cast, budget, settings):
    report(cast.A, raw=b"%PDF-" + os.urandom(2 * MB), name="synthetic-report.pdf")
    post(cast, "rep", "messages/send/", {"body": "SYNTHETIC question"})

    def hub():
        return Client(REMOTE_ADDR="127.0.0.1")

    job = (
        hub()
        .post(
            cast.page(cast.A, "internal/jobs/claim/"),
            {"kinds": ["draft_reply"]},
            content_type="application/json",
            headers=world.worker_headers(cast.worker_token),
        )
        .json()["job"]
    )
    with tenant_context(cast.A.id):
        from apps.ai_jobs.models import AIJob

        [file_id] = [key for key in AIJob.objects.get(id=job["id"]).source_snapshot if ":" not in key]

    def read():
        return hub().get(
            cast.page(cast.A, f"internal/jobs/{job['id']}/documents/{file_id}/"),
            headers={**world.worker_headers(cast.worker_token), "X-Job-Lease": job["lease"]},
        )

    budget.take(settings.FILE_MEMORY_BUDGET)
    refused = read()
    assert busy(refused) and refused.json()["error"] == "server_busy"
    budget.give(settings.FILE_MEMORY_BUDGET)
    assert read().status_code == 200 and budget.used == 0


def test_a_share_left_behind_is_given_back_when_the_thread_starts_its_next_request(cast, budget):
    capacity.for_download(64 * MB)  # an answer that was never closed
    assert budget.used == 128 * MB
    assert cast.client("owner_a").get(cast.page(cast.A, "api/messages/")).status_code == 200
    assert budget.used == 0


def test_a_request_waits_for_room_and_goes_ahead_when_another_finishes(settings, budget, monkeypatch):
    monkeypatch.setattr(capacity, "WAIT", 20)
    budget.take(settings.FILE_MEMORY_BUDGET)  # the request that is finishing
    outcome = []

    def second():
        try:
            capacity.for_download(64 * MB)
            outcome.append(budget.used)
        finally:
            capacity.release()

    waiting = threading.Thread(target=second, daemon=True)
    waiting.start()
    for _ in range(400):
        if budget.waiting:
            break
        threading.Event().wait(0.01)
    assert budget.waiting == 1 and not outcome
    budget.give(settings.FILE_MEMORY_BUDGET)
    waiting.join(10)
    assert outcome == [128 * MB] and budget.used == 0 and budget.waiting == 0


def test_only_two_requests_wait_and_the_rest_are_refused_at_once(settings, budget, monkeypatch):
    monkeypatch.setattr(capacity, "WAIT", 20)
    budget.take(settings.FILE_MEMORY_BUDGET)
    refused = []

    def another():
        try:
            capacity.for_download(64 * MB)
        except DomainError as error:
            refused.append(error.status)
        finally:
            capacity.release()

    threads = [threading.Thread(target=another, daemon=True) for _ in range(capacity.WAITERS)]
    for thread in threads:
        thread.start()
    for _ in range(400):
        if budget.waiting == capacity.WAITERS:
            break
        threading.Event().wait(0.01)
    assert budget.waiting == capacity.WAITERS
    with pytest.raises(capacity.Busy) as third:
        capacity.for_download(64 * MB)  # at once: the threads left are for ordinary pages
    assert (third.value.status, third.value.retry_after) == (503, capacity.RETRY_AFTER)
    budget.give(settings.FILE_MEMORY_BUDGET)
    for thread in threads:
        thread.join(10)
    assert refused == [] and budget.used == 0


def test_a_request_that_waited_too_long_is_refused(settings, budget, monkeypatch):
    monkeypatch.setattr(capacity, "WAIT", 0.2)
    budget.take(settings.FILE_MEMORY_BUDGET)
    with pytest.raises(capacity.Busy):
        capacity.for_upload(2 * MB)
    assert budget.waiting == 0 and budget.used == settings.FILE_MEMORY_BUDGET
