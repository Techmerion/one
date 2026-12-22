"""The relay: messages, office notes and the clients' own files, recordings included,
stay on the server 30 days from when they were offered, like the office's files (documents.expire_folder), and leave
once the office archive holds them and no server work needs them. Then a tombstone stays. Nothing is pushed to the
devices: people open or download what they want, when they want. The office archive fetches every offered item and acknowledges its exact envelope;
until it runs and holds everything, RELAY_PURGE stays off and none of these leaves the server.

Every function runs inside the business's tenant context; the ones that write expect the business lock (lock_audit_chain) to be held.
"""

import hashlib
import hmac
import json
from datetime import timedelta
from django.conf import settings
from django.db.models import Exists, F, OuterRef, Q
from django.db.models.functions import Coalesce, Greatest
from django.http import Http404
from django.utils import timezone
from core.errors import DomainError
from core.runtime import decrypt_text
from core.tenancy import current_scope
from apps.audit.services import record
from apps.documents.services import FOLDER_DAYS
from .models import Delivery

KINDS = ("message", "note", "file")
DEADLINE = timedelta(days=FOLDER_DAYS)  # one rule for everything on the server: 30 days
OBJECT_GRACE = timedelta(
    hours=1
)  # a download or bank pack that passed its gate before the purge still finishes
PAGE = 100
ACTIVE_JOBS = ("queued", "leased", "review")
# How many rows of one list a transaction of the sweep's retention work looks at (Turn below).
RETENTION_BATCH = 200
# When an item's envelope last changed: when it was offered (offered_since). A message's or a note's content is fixed
# from then; a file's changes (a publication, a transcript) set relay_from, which offers it again. Reading an item or
# the office accepting a file moves only updated_at.
CONTENT_AT = {
    "message": Coalesce("released_at", "created_at"),
    "note": F("created_at"),
    "file": Greatest(
        "created_at", Coalesce("scanned_at", "created_at"), Coalesce("relay_from", "created_at")
    ),
}


class Turn:
    """One client's ten-minute retention work in short transactions. Each takes the business lock for at most
    RETENTION_BATCH rows of each list, so the client's own writes wait for one batch and not for a backlog: the first
    pass with RELAY_PURGE on, or the first after a long stop, held the lock for every row past its 30 days, and a
    write waits 15 seconds at most (config/settings.py). `after` is where each list goes on, `more` says another
    transaction is needed, and `archive_short` is carried to the last one, which decides the office's alert."""

    DONE = "done"

    def __init__(self, now=None):
        self.now = now or timezone.now()
        self.after = {}
        self.more = False
        self.archive_short = False


def batch(rows, turn, key):
    """The rows of one list for this transaction, oldest first: all of them without a turn; with one, the next
    RETENTION_BATCH after the row the last transaction stopped at (a row that stays, because something still needs
    it, is not read again in the same turn)."""
    rows = rows.order_by("created_at", "id")
    if turn is None:
        return rows.iterator(chunk_size=200)
    mark = turn.after.get(key)
    if mark == Turn.DONE:
        return []
    if mark:
        rows = rows.filter(Q(created_at__gt=mark[0]) | Q(created_at=mark[0], id__gt=mark[1]))
    found = list(rows[: RETENTION_BATCH + 1])
    if len(found) > RETENTION_BATCH:
        found = found[:RETENTION_BATCH]
        turn.after[key] = (found[-1].created_at, found[-1].id)
        turn.more = True
    else:
        turn.after[key] = Turn.DONE
    return found


def gone():
    return DomainError(
        "item_gone",
        "Δεν υπάρχει πια στον διακομιστή: όλα μένουν εδώ 30 ημέρες. Αντίγραφο κρατά το γραφείο.",
        410,
    )


def _model(kind):
    from apps.documents.models import Document
    from apps.messaging.models import InternalNote, Message

    if kind not in KINDS:
        raise Http404
    return {"message": Message, "note": InternalNote, "file": Document}[kind]


def offered(kind):
    """Items whose content is final and released: a client's message at once, an office reply once released, a note
    at once, a client's file once its scan is clean, an office file once it is published (and clean)."""
    model = _model(kind)
    if kind == "message":
        return model.objects.filter(Q(direction="in") | Q(released_at__isnull=False))
    if kind == "note":
        return model.objects.all()
    return model.objects.filter(scan_state="clean").filter(Q(source="client") | Q(published=True))


def offered_since(kind, row):
    """The start of the item's 30 days. A publication, a release or a transcript offers it again and restarts them."""
    if kind == "message":
        return row.released_at or row.created_at
    if kind == "note":
        return row.created_at
    return max(t for t in (row.relay_from, row.scanned_at, row.created_at) if t)


def item(kind, item_id):
    row = offered(kind).filter(id=item_id).first()
    if not row:
        raise Http404
    if row.purged_at:
        raise gone()
    return row


def envelope(kind, row):
    """The exact bytes the office archive stores for this item and their SHA-256, built from the current content every
    time (never stored), so a transcript that arrives later changes them and the item is offered again. Only fields
    that never change after release are inside; people's names are not (the archive reads them from the member
    list)."""
    if row.purged_at:
        raise gone()
    if kind == "message":
        body = {
            "direction": row.direction,
            "automatic": row.automatic,
            "reply_to_id": str(row.reply_to_id or ""),
            # Office replies are signed "Το γραφείο" on every screen, so the member of staff is not named.
            "sender_id": "" if row.direction == "out" else str(row.sender_id or ""),
            "document_id": str(row.document_id or ""),
            "text": decrypt_text(row.body_enc, "message", row.business_id, row.id),
        }
    elif kind == "note":
        body = {
            "message_id": str(row.message_id),
            "author_id": str(row.author_id or ""),
            "text": decrypt_text(row.body_enc, "internal-note", row.business_id, row.id),
        }
    else:
        body = {
            "name": row.name,
            "mime": row.mime,
            "doc_kind": row.kind,
            "period": row.period,
            "source": row.source,
            "size": row.size,
            "sha256": row.sha256,
            "scripts_approved": row.scripts_approved,
            # A recording's transcript travels with it; other extracted text stays a server-side working copy.
            "text": decrypt_text(row.text_enc, "document-text", row.business_id, row.id)
            if row.mime.startswith("audio/")
            else "",
        }
    body.update(
        kind=kind, id=str(row.id), business_id=str(row.business_id), created_at=row.created_at.isoformat()
    )
    raw = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return raw, hashlib.sha256(raw).hexdigest()


def archived(kind, row):
    """The office archive acknowledged the item's current envelope."""
    return Delivery.objects.filter(
        kind=kind, item_id=row.id, device__isnull=True, sha256=envelope(kind, row)[1]
    ).exists()


def known(item_id):
    """Whether an id names an item of this business: the listing's cursor must (an unknown one would start over)."""
    return bool(item_id) and any(_model(kind).objects.filter(id=item_id).exists() for kind in KINDS)


def waiting(after=None, limit=PAGE):
    """What the office archive still needs, oldest first: every offered item, withdrawn ones included, whose current
    envelope it has not acknowledged. `after` continues from an item id. Returns (items, more)."""
    mark = None
    if after:
        for kind in KINDS:
            mark = _model(kind).objects.filter(id=after).values_list("created_at", "id").first() or mark
    found = []
    for kind in KINDS:
        # An acknowledgement newer than the item's last content change is certainly current; anything else, a tie on
        # the clock included, is checked.
        current = Delivery.objects.filter(
            kind=kind, item_id=OuterRef("id"), device__isnull=True, delivered_at__gt=OuterRef("content_at")
        )
        rows = (
            offered(kind)
            .filter(purged_at__isnull=True)
            .annotate(content_at=CONTENT_AT[kind])
            .exclude(Exists(current))
        )
        if mark:
            rows = rows.filter(Q(created_at__gt=mark[0]) | Q(created_at=mark[0], id__gt=mark[1]))
        taken = 0
        for row in rows.order_by("created_at", "id").iterator(chunk_size=200):
            raw, digest = envelope(kind, row)
            if Delivery.objects.filter(
                kind=kind, item_id=row.id, device__isnull=True, sha256=digest
            ).exists():
                continue
            found.append(
                (
                    row.created_at,
                    str(row.id),
                    {
                        "kind": kind,
                        "id": str(row.id),
                        "sha256": digest,
                        "size": row.size if kind == "file" else len(raw),
                    },
                )
            )
            taken += 1
            if taken > limit:
                break
    found.sort(key=lambda entry: entry[:2])
    return [entry[2] for entry in found[:limit]], len(found) > limit


def acknowledge(kind, item_id, sha256):
    """The office archive stored this envelope. Only the current envelope counts; a started download, or an
    acknowledgement of other bytes, never does."""
    row = item(kind, item_id)
    digest = envelope(kind, row)[1]
    if not isinstance(sha256, str) or not hmac.compare_digest(sha256, digest):
        raise DomainError("envelope_changed", "Το περιεχόμενο άλλαξε στο μεταξύ. Συγχρονίστε ξανά.", 409)
    if Delivery.objects.filter(kind=kind, item_id=row.id, device=None, sha256=digest).exists():
        # Given again after its answer was lost on the way back: the copy is already recorded, and the audit trail
        # keeps one acceptance of it, not one per try.
        return row
    now = timezone.now()
    Delivery.objects.update_or_create(
        kind=kind, item_id=row.id, device=None, defaults={"sha256": digest, "delivered_at": now}
    )
    if kind == "file" and row.source == "client" and not row.office_accepted:
        row.office_accepted = True
        row.accepted_at = now
        row.save(update_fields=["office_accepted", "accepted_at", "updated_at"])
    record("relay.archived", row.id, None, {"kind": kind, "sha256": digest}, "service")
    return row


# -- The 30 days: only with RELAY_PURGE on, which waits for the office archive. --


def _naming(row):
    key = str(row.id)
    return (
        Q(subject_id=row.id) | Q(source_snapshot__has_key=key) | Q(source_snapshot__has_key="message:" + key)
    )


def holds(kind, row):
    """Server work that still needs the content: it keeps the item until it finishes (or the 30 days cancel it)."""
    from apps.ai_jobs.models import AIJob
    from apps.messaging.models import DraftReply

    reasons = []
    if AIJob.objects.filter(_naming(row), status__in=ACTIVE_JOBS).exists():
        reasons.append("ai_job")
    drafts = DraftReply.objects.filter(status="review")
    if drafts.filter(
        Q(message_id=row.id) if kind == "message" else Q(source_snapshot__has_key=str(row.id))
    ).exists():
        reasons.append("draft")
    if kind == "file":
        # A file under publication is not offered until it is published, which closes its submission.
        from apps.approvals.models import Approval

        if Approval.objects.filter(document_id=row.id, decision="pending").exists():
            reasons.append("approval")  # never cancelled: the approver must see the file
    return reasons


def purge(kind, row, reason, now=None):
    """The content goes, the row stays as the tombstone (who, when, kind, period, size, sha256, a file's name), and so
    do the copies: the payloads of AI jobs and drafts that named it. A file's storage object goes an hour later
    (delete_objects)."""
    from apps.ai_jobs.models import AIJob
    from apps.messaging.models import DraftReply

    now = now or timezone.now()
    if kind == "file":
        row.text_enc = b""
        from apps.publishing.services import forget_words

        forget_words(row.id, now)  # a report's summary, change note and script go with its file
        fields = ["text_enc"]
    else:
        row.body_enc = b""  # a retry is still recognised: it is compared with the request digest, which stays
        fields = ["body_enc"]
    row.purged_at = now
    row.save(update_fields=fields + ["purged_at", "updated_at"])
    AIJob.objects.filter(_naming(row)).update(input_enc=b"")
    if kind == "message":
        DraftReply.objects.filter(message_id=row.id).update(body_enc=b"")
    record("relay.purged", row.id, None, {"kind": kind, "reason": reason}, "system")


def _end_work(kind, row, now):
    """Day 30: the work that holds the item is cancelled, on every sweep while the item stays, so work started after
    the 30 days is cancelled too. An approval still waiting keeps its file."""
    from apps.ai_jobs.models import AIJob
    from apps.messaging.models import DraftReply

    AIJob.objects.filter(_naming(row), status__in=ACTIVE_JOBS).update(
        status="stale",
        error_code="relay_deadline",
        input_enc=b"",
        lease_hash="",
        lease_until=None,
        updated_at=now,
    )
    DraftReply.objects.filter(status="review").filter(
        Q(message_id=row.id) if kind == "message" else Q(source_snapshot__has_key=str(row.id))
    ).update(status="expired", body_enc=b"", updated_at=now)


def started():
    """When this business's relay clock started: the first sweep with RELAY_PURGE on. Nothing could leave before, so
    an item offered earlier gets its 30 days from then."""
    from apps.audit.models import AuditEvent

    marks = (
        AuditEvent.objects.filter(event="relay.started")
        .order_by("sequence")
        .values_list("created_at", flat=True)
    )
    if not marks.exists():
        record("relay.started", current_scope().business_id, None, {}, "system")
    return marks.first()


def sweep(now=None, turn=None):
    """Sweep step, under the business lock. AV-rejected malware is always purged (never offered or kept). With
    RELAY_PURGE on: an item past its 30 days loses the server work that held it and leaves once the office archive
    holds it. The office's files are left to their own 30 days (documents.expire_folder). While the archive lacks an
    item past its 30 days, the item stays and the office is told; the alert closes when the archive holds every such
    item. With a `turn` (the sweep command), one batch of each list; the alert is decided by the turn's last one."""
    from apps.ai_jobs.models import AIJob
    from apps.businesses.models import OfficeAlert
    from apps.businesses.services import raise_alert
    from apps.documents.models import Document
    from apps.documents.services import shelf

    now = now or (turn.now if turn else timezone.now())
    for document in batch(
        Document.objects.filter(scan_state="rejected", purged_at__isnull=True), turn, "rejected"
    ):
        purge(
            "file", document, "rejected", now
        )  # never offered: malware is not kept, with or without RELAY_PURGE
    if not settings.RELAY_PURGE:
        return
    start = started()
    archive_short = turn.archive_short if turn else False
    # Nothing has had its 30 days until 30 days after the relay clock started.
    for kind in KINDS if start + DEADLINE <= now else ():
        due = (
            offered(kind)
            .filter(purged_at__isnull=True)
            .annotate(content_at=CONTENT_AT[kind])
            .filter(content_at__lte=now - DEADLINE)
        )
        for row in batch(due, turn, "due:" + kind):
            if kind == "file" and shelf(row) in ("folder", "bank"):
                continue  # the office's files stay their 30 days whoever holds them (documents.expire_folder)
            _end_work(kind, row, now)
            if not archived(kind, row):
                archive_short = True
            elif not holds(kind, row):
                purge(kind, row, "thirty_days", now)
    # A narration or video waits unpublished for the office's approval, which needs its job in review. Once the job
    # left review (the 30 days cancelled it), it can never be offered, so it goes.
    review = AIJob.objects.filter(output_document=OuterRef("pk"), status="review")
    abandoned = Document.objects.filter(source="worker", published=False, purged_at__isnull=True).exclude(
        Exists(review)
    )
    for document in batch(abandoned, turn, "abandoned"):
        purge("file", document, "abandoned", now)
    if turn:
        turn.archive_short = archive_short
        if turn.more:
            return  # the lists are not at their end: the turn's last transaction says whether the archive is behind
    if archive_short:
        raise_alert("archive_behind", "business", current_scope().business_id, "archive_missing_items")
    else:
        OfficeAlert.objects.filter(kind="archive_behind", resolved_at__isnull=True).update(
            resolved_at=now, resolution="cleared", updated_at=now
        )


def delete_objects(business_id, now=None):
    """Outside any transaction (storage I/O, as reconcile_orphans): the stored objects of files purged over an hour
    ago. A row is marked once its object is gone, so a failed delete is tried again; one object that keeps failing
    does not hold up the others, and its error is raised after they are marked, for the sweep to report.
    Always on: without RELAY_PURGE the only purge is the folder's 30 days (documents.expire_folder)."""
    from django.core.files.storage import storages
    from apps.audit.services import lock_audit_chain
    from apps.documents.models import Document
    from core.tenancy import tenant_context

    cutoff = (now or timezone.now()) - OBJECT_GRACE
    with tenant_context(business_id):
        rows = list(
            Document.objects.filter(purged_at__lt=cutoff, object_deleted_at__isnull=True).values_list(
                "id", "storage_key"
            )[:200]
        )
    done, failed = [], None
    for document_id, key in rows:
        try:
            storages["default"].delete(key)  # deleting a missing object is not an error
        except Exception as exc:  # noqa: BLE001 - kept, re-raised below once the others are marked
            failed = failed or exc
            continue
        done.append(document_id)
    if done:
        with tenant_context(business_id):
            lock_audit_chain()
            Document.objects.filter(id__in=done).update(object_deleted_at=timezone.now())
    if failed:
        raise failed
    return len(done)


def retention_report(now=None):
    """Read-only retention preview for the current tenant.
    Lists what the next sweep would remove (and under which rule) and what is past 30 days but stays (and why).
    IDs, kinds, dates and counts only — never content. Writes nothing: never calls started(), never locks or alters
    the audit chain, never raises alerts."""
    from collections import Counter
    from apps.ai_jobs.models import AIJob
    from apps.approvals.models import Approval
    from apps.audit.models import AuditEvent
    from apps.documents.models import Document
    from apps.documents.services import shelf, shelf_filter
    from apps.publishing.models import Version

    now = now or timezone.now()
    relay_purge_on = bool(settings.RELAY_PURGE)
    clock_started = (
        AuditEvent.objects.filter(event="relay.started")
        .order_by("sequence")
        .values_list("created_at", flat=True)
        .first()
    )
    will_remove = []
    kept = []
    seen_files = set()

    # 1. Virus-scanner rejected files: always purged at the next sweep.
    for doc in Document.objects.filter(scan_state="rejected", purged_at__isnull=True).order_by("created_at"):
        will_remove.append(
            {
                "id": str(doc.id),
                "kind": "file",
                "rule": "rejected_malware",
                "since": doc.created_at.isoformat(),
            }
        )
        seen_files.add(doc.id)

    # 2. Office files in folder/bank and narrations: always expire after FOLDER_DAYS unless a pending approval holds
    # them.
    narrations = Q(id__in=Version.objects.exclude(audio_id=None).values("audio_id")) | Q(
        id__in=AIJob.objects.filter(kind="narrate", status="applied")
        .exclude(output_document_id=None)
        .values("output_document_id")
    )
    folder_due = (
        Document.objects.filter(
            shelf_filter("folder") | shelf_filter("bank") | narrations, purged_at__isnull=True
        )
        .annotate(start=CONTENT_AT["file"])
        .filter(start__lte=now - DEADLINE)
        .order_by("created_at")
    )
    for row in folder_due.iterator(chunk_size=200):
        if row.id in seen_files:
            continue
        seen_files.add(row.id)
        entry = {
            "id": str(row.id),
            "kind": "file",
            "rule": "folder_expired",
            "since": row.start.isoformat(),
        }
        if Approval.objects.filter(document_id=row.id, decision="pending").exists():
            kept.append({**entry, "reasons": ["pending_approval"]})
        else:
            will_remove.append(entry)

    # 3. Clients' messages, notes, voice notes and client-uploaded files: 30 days + RELAY_PURGE + archive + no
    # approval.
    for kind in KINDS:
        due = (
            offered(kind)
            .filter(purged_at__isnull=True)
            .annotate(content_at=CONTENT_AT[kind])
            .filter(content_at__lte=now - DEADLINE)
            .order_by("created_at")
        )
        for row in due.iterator(chunk_size=200):
            if kind == "file" and (row.id in seen_files or shelf(row) in ("folder", "bank")):
                continue
            if kind == "file":
                seen_files.add(row.id)
            reasons = []
            if not relay_purge_on:
                reasons.append("relay_purge_off")
            elif clock_started is None:
                reasons.append("relay_clock_not_started")
            elif clock_started + DEADLINE > now:
                reasons.append("relay_clock_grace")
            if not archived(kind, row):
                reasons.append("archive_missing")
            if kind == "file" and Approval.objects.filter(document_id=row.id, decision="pending").exists():
                reasons.append("pending_approval")
            entry = {
                "id": str(row.id),
                "kind": kind,
                "rule": "relay_thirty_days",
                "since": row.content_at.isoformat(),
            }
            if reasons:
                kept.append({**entry, "reasons": reasons})
            else:
                will_remove.append(entry)

    # 4. Unpublished worker narration/video whose review job left review (requires RELAY_PURGE).
    review = AIJob.objects.filter(output_document=OuterRef("pk"), status="review")
    abandoned = (
        Document.objects.filter(source="worker", published=False, purged_at__isnull=True)
        .exclude(Exists(review))
        .order_by("created_at")
    )
    for doc in abandoned.iterator(chunk_size=200):
        if doc.id in seen_files:
            continue
        seen_files.add(doc.id)
        entry = {
            "id": str(doc.id),
            "kind": "file",
            "rule": "abandoned_worker_output",
            "since": doc.created_at.isoformat(),
        }
        if relay_purge_on:
            will_remove.append(entry)
        elif doc.created_at <= now - DEADLINE:
            kept.append({**entry, "reasons": ["relay_purge_off"]})

    # 5. Stored objects behind already-purged files over OBJECT_GRACE ago (always on).
    cutoff = now - OBJECT_GRACE
    for doc_id, purged_at in (
        Document.objects.filter(purged_at__lt=cutoff, object_deleted_at__isnull=True)
        .order_by("purged_at")
        .values_list("id", "purged_at")[:200]
    ):
        will_remove.append(
            {
                "id": str(doc_id),
                "kind": "storage_object",
                "rule": "purged_object_delete",
                "since": purged_at.isoformat(),
            }
        )

    by_rule = Counter(item["rule"] for item in will_remove)
    kept_by_reason = Counter(r for item in kept for r in item["reasons"])
    return {
        "business_id": str(current_scope().business_id),
        "checked_at": now.isoformat(),
        "relay_purge": relay_purge_on,
        "relay_started_at": clock_started.isoformat() if clock_started else None,
        "counts": {
            "will_remove": len(will_remove),
            "kept_past_30_days": len(kept),
            "by_rule": dict(sorted(by_rule.items())),
            "kept_by_reason": dict(sorted(kept_by_reason.items())),
        },
        "will_remove": will_remove,
        "kept_past_30_days": kept,
    }


def clean_finished_work(now=None):
    """Always on, under the business lock: an AI job that finished keeps no payload, and a draft that left review
    keeps no text (the sent text is a message of its own)."""
    from apps.ai_jobs.models import AIJob
    from apps.messaging.models import DraftReply

    settled = (now or timezone.now()) - timedelta(hours=1)
    AIJob.objects.filter(status__in=["applied", "failed", "stale"], updated_at__lt=settled).exclude(
        input_enc=b""
    ).update(input_enc=b"")
    DraftReply.objects.exclude(status="review").exclude(body_enc=b"").update(body_enc=b"")
