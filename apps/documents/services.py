import io
import json
import time
import zipfile
from datetime import timedelta
from django.conf import settings
from django.utils import timezone
from django.http import Http404
from core.crypto import digest
from core.errors import DomainError
from core.policy import membership_for, check_download, OFFICE
from core.tenancy import current_scope
from core.validation import safe_filename
from apps.audit.services import record
from .models import Document
from .storage import read_object, stage_upload, StagedFile


def receive_file(upload, actor=None, source="client", right="documents", kind="", period=""):
    """Record an upload as a quarantined document. Request uploads arrive already staged (encrypted and stored
    before the business lock, see core/http.py); anything else is staged here."""
    staged = upload if isinstance(upload, StagedFile) else getattr(upload, "staged", None)
    if staged is None:
        staged = stage_upload(upload, current_scope().business_id)
    if staged.business_id != str(current_scope().business_id):
        raise DomainError("staged_file_wrong_business", status=409)
    document = Document(
        id=staged.document_id,
        name=staged.name,
        mime=staged.mime,
        kind=kind,
        period=period,
        source=source,
        right=right,
        sha256=staged.sha256,
        size=staged.size,
        uploaded_by=actor,
        storage_key=staged.storage_key,
    )  # quarantined until the scan says otherwise
    document.business_id = current_scope().business_id
    document.save(force_insert=True)
    record("document.received", document.id, actor, {"sha256": document.sha256, "bytes": document.size})
    from apps.documents.tasks import scan_document
    from core.queue import defer_reliably

    # The sweep's lock: a scan that killed the files worker is not run again by itself.
    defer_reliably(
        scan_document,
        lock=f"scan:{document.id}",
        business_id=str(document.business_id),
        document_id=str(document.id),
    )
    return document


def scan_bytes(raw, scanner=None):
    """No database transaction is needed while talking to ClamAV."""
    try:
        if scanner is None:
            from . import clamav

            scanner = clamav.Scanner(host=settings.CLAMAV_HOST, port=settings.CLAMAV_PORT, timeout=60)
        result = scanner.instream(io.BytesIO(raw))
        outcome, _signature = result["stream"]
        if outcome not in {"OK", "FOUND"}:
            return "quarantined", "scanner_error"
        return ("clean", "clamav_clean") if outcome == "OK" else ("rejected", "malware_found")
    except Exception:
        return "quarantined", "scanner_unavailable"


def apply_scan(document, state, detail):
    if state not in {"clean", "rejected", "quarantined"}:
        raise DomainError("invalid_scan_result")
    if document.purged_at:
        return False  # the relay is done with it: a late result changes nothing
    document.scan_state = state
    document.scan_detail = detail
    fields = ["scan_state", "scan_detail", "updated_at"]
    if state != "quarantined":
        document.scanned_at = timezone.now()
        fields.append("scanned_at")
    document.save(update_fields=fields)
    record("document.scan_finished", document.id, metadata={"state": state})
    if state == "rejected":
        from apps.publishing.models import Submission
        from apps.publishing.services import notify_submission

        for item in Submission.objects.select_for_update().filter(document=document, status="received"):
            item.status = "exception"
            item.script_checks = {"ok": False, "errors": ["file_rejected"]}
            item.save()
            notify_submission(
                item, f"publication-exception:{item.id}", "Ελέγξτε το απορριφθέν αρχείο. Δεν δημοσιεύτηκε."
            )
        if document.source == "client":
            # Sent for a document the office asked for: an answer with nothing usable is no answer.
            from apps.obligations.document_requests import file_failed

            file_failed(document)
        elif document.source == "worker":
            from apps.ai_jobs.services import settle_voice_reply

            settle_voice_reply(document, clean=False)  # a spoken copy the check refused never shows
    elif state == "clean" and document.source == "client":
        from apps.obligations.document_requests import file_checked

        file_checked(document)  # the office's page that showed it «Ελέγχεται» is from before
    return state == "clean"


# A file the files worker died on this many times, while scanning it (killed out of memory, a crash), is not scanned
# again: it may be what kills it. The office's labels say "three times" (core/templatetags/labels.py).
SCAN_DEATHS = 3
SCAN_STOPPED = "scan_stopped"


def scan_word(document):
    """A file's virus check as the office API names it: `clean`, `quarantined` (being checked), `rejected`, or
    `scan_stopped` (the check stopped for good: it never opens, and a new copy is the way back)."""
    return SCAN_STOPPED if document.scan_detail == SCAN_STOPPED else document.scan_state


def scan_interrupted(document_id):
    """Sweep step, under the business lock: the files worker died while it scanned this file, and the sweep freed its
    job (core.queue.release_stalled_scans). Each death is counted in the audit chain, and the sweep offers the scan
    again, until the SCAN_DEATHS-th: then the file is never scanned again. It stays quarantined, so it never opens
    unscanned, for anyone; a publication of it stops with the reason, and for a client's file the office is told to
    ask for it again."""
    from apps.audit.models import AuditEvent

    document = Document.objects.select_for_update().filter(id=document_id, scan_state="quarantined").first()
    if not document or document.scan_detail == SCAN_STOPPED:
        return
    record("document.scan_interrupted", document.id, actor_kind="automation")
    if (
        AuditEvent.objects.filter(event="document.scan_interrupted", object_id=str(document.id)).count()
        < SCAN_DEATHS
    ):
        return
    document.scan_detail = SCAN_STOPPED
    document.save(update_fields=["scan_detail", "updated_at"])
    record("document.scan_stopped", document.id, actor_kind="automation")
    from apps.publishing.models import Submission
    from apps.publishing.services import notify_submission

    publications = list(Submission.objects.select_for_update().filter(document=document, status="received"))
    for item in publications:  # as for a rejected file (apply_scan): the office sees why, and sends it again
        item.status = "exception"
        item.script_checks = {"ok": False, "errors": [SCAN_STOPPED]}
        item.save()
        notify_submission(
            item, f"publication-exception:{item.id}", "Στείλτε ξανά το αρχείο. Δεν δημοσιεύτηκε."
        )
    if not publications:
        from apps.businesses.services import raise_alert

        raise_alert(SCAN_STOPPED, "document", document.id, SCAN_STOPPED)
    if document.source == "client":
        from apps.obligations.document_requests import file_failed

        file_failed(document)  # as for a file the check refused (apply_scan)


def accessible_document(user, document_id, clean=True, purged_ok=False):
    """`purged_ok` is for callers that only need the row (marking a message read, a note): the tombstone of a file
    the relay delivered. Everyone else gets 410: its content is no longer on the server."""
    document = Document.objects.filter(id=document_id).first()
    if not document:
        raise Http404
    member = membership_for(user, document.right)
    if document.withdrawn:
        raise Http404
    # A file sent in a message is as private as the message, whoever made it (staff, worker voice copy, client), and
    # for office staff too: a member of staff without payroll does not get the payroll reply's audio.
    from apps.messaging.models import Message
    from apps.messaging.services import is_visible

    related = list(Message.objects.filter(document=document))
    if related and not any(is_visible(member, user, item) for item in related):
        raise Http404
    if document.source == "worker":  # a report's narration or video is as private as the report
        from apps.publishing.services import media_refused

        if media_refused(user, member, [document]):
            raise Http404
    if (
        member.role not in OFFICE
        and not document.published
        and document.uploaded_by_id != user.pk
        and not related
    ):
        # A co-worker's upload: through a message this person may read, or sent for this person's approval.
        from apps.approvals.models import Approval

        if (
            document.source != "client"
            or not Approval.objects.filter(document=document, approver=user).exists()
        ):
            raise Http404
    if document.purged_at and not purged_ok:
        from apps.relay.services import gone

        raise gone()
    if clean and document.scan_state != "clean":
        raise DomainError("file_not_clean", "Το αρχείο αναμένει έλεγχο ή έχει απορριφθεί.", 423)
    return document


# Where a file shows: what the office sends in «Ο φάκελός σας», what it adds for the bank in
# «Τραπεζικός φάκελος», every recording in «Φωνητικά», and what the client sent on its own.
SHELVES = ("folder", "bank", "voice", "sent")
FOLDER_DAYS = 30  # the office's files stay downloadable for a month, "no more than that"


def shelf_filter(name):
    """One shelf's documents, as a query. An office file is on a shelf once it is published."""
    from django.db.models import Q

    audio = Q(mime__startswith="audio/")
    office = Q(published=True) & ~Q(source="client") & ~audio
    return {
        "voice": audio,
        "bank": office & Q(kind="bank"),
        "folder": office & ~Q(kind="bank"),
        "sent": Q(source="client") & ~audio,
    }[name]


def corrected_since():
    """Office files whose report the office corrected since: the folders and the bank's ZIP show only the newest, and
    the older ones open from its version history until their 30 days end. A file sent again as
    the newest version is current again. A report's video or narration is current while it hangs on a published
    version: one of a corrected report, or one another approved video replaced, is not."""
    from django.db.models import Q
    from apps.publishing.models import Version

    published = Version.objects.filter(status="published")
    return Q(id__in=Version.objects.filter(status="superseded").values("document_id")) & ~Q(
        id__in=published.values("document_id")
    ) | Q(source="worker") & ~Q(id__in=published.exclude(video__isnull=True).values("video_id")) & ~Q(
        id__in=published.exclude(audio__isnull=True).values("audio_id")
    )


CORRECTED = "Ένα από τα αρχεία διορθώθηκε στο μεταξύ. Ανανεώστε τη σελίδα και επιλέξτε ξανά."


def refuse_corrected(documents):
    """A ZIP of chosen files takes only current ones: a page opened before a correction offered the older file, and its
    ZIP sent it as if it were current. Each older one still downloads on its own, from the version history."""
    if Document.objects.filter(id__in=[d.id for d in documents]).filter(corrected_since()).exists():
        raise DomainError("document_corrected", CORRECTED, 409)


def shelf(document):
    """The shelf of one document, or None for office work not yet published."""
    if document.mime.startswith("audio/"):
        return "voice"
    if document.source == "client":
        return "sent"
    if not document.published:
        return None
    return "bank" if document.kind == "bank" else "folder"


def available_until(document):
    """The last moment the server gives an office file of «Ο φάκελός σας» or the bank folder: FOLDER_DAYS from when it
    was published (a publication restarts them). None for every other file: those leave after their own 30 days only
    once the office archive holds them (relay.sweep), so no date can be promised."""
    if shelf(document) not in ("folder", "bank"):
        return None
    return max(t for t in (document.relay_from, document.scanned_at, document.created_at) if t) + timedelta(
        days=FOLDER_DAYS
    )


AUDIO_EXTENSIONS = {
    "audio/webm": "webm",
    "audio/ogg": "ogg",
    "audio/mpeg": "mp3",
    "audio/mp4": "m4a",
    "audio/wav": "wav",
}


def display_name(document):
    """A file's name as people read it. A recording is named by its time, «Φωνητικό · 19/10/2026 14:05», never by the
    browser's «voice-note.webm»."""
    if not document.mime.startswith("audio/"):
        return document.name
    return "Φωνητικό · " + timezone.localtime(document.created_at).strftime("%d/%m/%Y %H:%M")


def folder_title(document, version=None, report=None):
    """A file's title as the folders show it: the newest version's that carries it, a narration's or video's by its
    report's (publishing.media_reports), else its name. One rule for the folders and the office's unopened files."""
    if version and version.title:
        return version.title
    if report:
        return ("Βίντεο: " if document.mime.startswith("video/") else "Αφήγηση: ") + report.title
    return display_name(document)


def days_left(until, today=None):
    """Whole days from today to the day a file leaves (available_until), in Greek time: 0 from that day on, for a file
    a pending approval still keeps on the server (expire_folder)."""
    return max(0, (timezone.localtime(until).date() - (today or timezone.localdate())).days)


def left_label(days):
    return "Λήγει σήμερα" if days <= 0 else "Λήγει αύριο" if days == 1 else f"Λήγει σε {days} ημέρες"


def download_name(document):
    """The name a saved file gets: the office's own name for its files, «Φωνητικό 19-10-2026 14.05.webm» for a
    recording."""
    if not document.mime.startswith("audio/"):
        return document.name
    return (
        "Φωνητικό "
        + timezone.localtime(document.created_at).strftime("%d-%m-%Y %H.%M")
        + "."
        + AUDIO_EXTENSIONS.get(document.mime, "audio")
    )


def expire_folder(now=None, turn=None):
    """Always on, under the business lock: the office's files leave the server FOLDER_DAYS after their publication, as
    the relay's purge leaves them (the row stays as the tombstone; the stored object goes an hour later), unless a
    pending approval still needs them; server work about them ends that day. The office keeps the originals. Returns
    how many went. With a `turn` (the sweep command), one batch of them (relay.services.Turn)."""
    from apps.relay.services import CONTENT_AT, _end_work, batch, holds, purge

    now = now or (turn.now if turn else timezone.now())
    from django.db.models import Q
    from apps.ai_jobs.models import AIJob
    from apps.publishing.models import Version

    # On «Φωνητικά», from the office: a narration on its report, and one a newer approval replaced.
    narrations = Q(id__in=Version.objects.exclude(audio_id=None).values("audio_id")) | Q(
        id__in=AIJob.objects.filter(kind="narrate", status="applied")
        .exclude(output_document_id=None)
        .values("output_document_id")
    )
    due = (
        Document.objects.filter(
            shelf_filter("folder") | shelf_filter("bank") | narrations, purged_at__isnull=True
        )
        .annotate(start=CONTENT_AT["file"])
        .filter(start__lte=now - timedelta(days=FOLDER_DAYS))
    )
    gone = 0
    for row in batch(due, turn, "folder"):
        # Day 30 ends the work that held it, as the relay's sweep does: a draft left in review or a job about the file
        # kept it for as long as it waited. A pending approval still keeps it.
        _end_work("file", row, now)
        if not holds("file", row):
            purge("file", row, "folder_expired", now)
            gone += 1
    return gone


def visible_documents(user, member, before=None, limit=100, on=None):
    """A documents page: the same rules as accessible_document, in three queries instead of several per file; `on` one
    shelf. Returns (documents, more)."""
    from django.db.models import Q
    from apps.messaging.models import Message
    from apps.messaging.services import is_visible
    from apps.publishing.services import media_refused

    docs = Document.objects.filter(withdrawn=False, right__in=member.rights).defer(
        "text_enc"
    )  # not shown here
    if on:
        docs = docs.filter(shelf_filter(on))
    if on in (None, "voice"):
        from apps.ai_jobs.models import AIJob

        # A spoken copy of a reply is listed once it is in the conversation: not while its check runs, and not one
        # that was dropped at the end of it (ai_jobs.settle_voice_reply).
        docs = docs.exclude(
            id__in=AIJob.objects.filter(kind="voice_reply")
            .exclude(status="applied")
            .exclude(output_document_id=None)
            .values("output_document_id")
        )
    if on in ("folder", "bank"):
        docs = docs.exclude(corrected_since())
    if member.role not in OFFICE:
        docs = docs.filter(Q(published=True) | Q(uploaded_by=user))
    if before:
        mark = Document.objects.filter(id=before).values_list("created_at", flat=True).first()
        # Ties on created_at (files saved in the same instant) are split by id, or the next page skipped them.
        if mark:
            docs = docs.filter(Q(created_at__lt=mark) | Q(created_at=mark, id__lt=before))
    picked = []
    for chunk_start in range(0, 10_000, 200):
        chunk = list(docs.order_by("-created_at", "-id")[chunk_start : chunk_start + 200])
        if not chunk:
            break
        related = {}
        for message in Message.objects.filter(document_id__in=[d.id for d in chunk]):
            related.setdefault(message.document_id, []).append(message)
        chunk = [
            d for d in chunk if d.id not in related or any(is_visible(member, user, m) for m in related[d.id])
        ]
        refused = media_refused(user, member, chunk)  # a report's narration or video
        chunk = [d for d in chunk if d.id not in refused]
        for doc in chunk:
            if len(picked) == limit:
                return picked, True
            picked.append(doc)
    return picked, False


def accept_document(user, document_id):
    membership_for(user, office=True)
    document = accessible_document(
        user, document_id, purged_ok=True
    )  # a flag on the row: the office holds the file
    document.office_accepted = True
    document.accepted_by = user
    document.accepted_at = timezone.now()
    document.save(update_fields=["office_accepted", "accepted_by", "accepted_at", "updated_at"])
    record("document.accepted", document.id, user)
    return document


def bank_pack_select(user, ids=None):
    """Phase 1 (short transaction): which documents, all accessible to this user right now."""
    check_download()
    documents = pack_exportable([accessible_document(user, i) for i in pack_ids(ids)])
    refuse_corrected(documents)
    return documents


def pack_ids(ids):
    """What one ZIP of chosen files is: 1 to 50 different files, ..."""
    if not ids or len(ids) > 50 or len(ids) != len(set(str(i) for i in ids)):
        raise DomainError("select_1_to_50_unique_files")
    return ids


def pack_exportable(documents):
    """... no page that runs code, and 256 MiB at most in all."""
    if any(d.mime == "text/html" for d in documents):
        raise DomainError("active_html_not_exportable", status=409)
    if sum(d.size for d in documents) > 256 * 1024 * 1024:
        raise DomainError("bank_pack_too_large", status=413)
    return documents


def bank_pack_build(documents):
    """Phase 2 (no transaction, no lock): read every object and build the ZIP. In memory it costs the ZIP so far and
    the one file in hand (twice while that file is read, storage.read_object): at most the files' sizes together plus
    the largest of them (core/capacity.py counts on it)."""
    buffer = io.BytesIO()
    manifest = []
    taken = {"manifest.json"}
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for doc in documents:
            raw = read_object(doc)
            filename = unique_name(safe_filename(doc.name), taken)
            pack_member(archive, filename, raw)
            manifest.append(
                {"id": str(doc.id), "file": filename, "sha256": digest(raw), "period": doc.period}
            )
            del raw  # not kept while the next file is read
        archive.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
    return buffer.getvalue()  # the buffer itself, not a copy of it


def pack_member(archive, filename, raw):
    """archive.writestr(filename, raw), a megabyte at a time: compressed in one piece, a file that does not compress
    (a PDF, a photo) took about twice its size again beside the ZIP while it was added."""
    member = zipfile.ZipInfo(filename, time.localtime()[:6])
    member.compress_type = archive.compression
    member.file_size = len(raw)
    with archive.open(member, "w") as out, memoryview(raw) as view:
        for start in range(0, len(view), 1024 * 1024):
            with view[start : start + 1024 * 1024] as part:
                out.write(part)


def unique_name(name, taken):
    """`name`, or «name (2).ext» and on, so that two files of the same name both reach the ZIP."""
    stem, dot, ext = name.rpartition(".") if "." in name else (name, "", "")
    candidate, number = name, 1
    while candidate.casefold() in taken:
        number += 1
        candidate = f"{stem} ({number}){dot}{ext}"
    taken.add(candidate.casefold())
    return candidate


def bank_pack_release(user, documents):
    """Phase 3 (release gate, under the lock): paused downloads, a removed right or a withdrawn or changed file
    that committed meanwhile must win. The caller re-read the device and access when it took the lock."""
    check_download()
    for doc in documents:
        if accessible_document(user, doc.id).sha256 != doc.sha256:
            raise DomainError("document_changed", status=409)
    refuse_corrected(documents)  # a correction published while the ZIP was built
    record("bank_pack.downloaded", "selection", user, {"ids": [str(d.id) for d in documents]})
