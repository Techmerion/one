import json
from django.db.models import Max
from django.utils import timezone
from core.errors import DomainError
from core.validation import (
    check_publication,
    ai_publication_matches,
    unsupported_amounts,
    period,
    afm,
    deep_link,
    publication_envelope,
    envelope_digest,
    check_envelope,
    html_review_reasons,
    text,
)
from core.crypto import canonical, digest
from core.runtime import encrypt_text, decrypt_text
from core.policy import membership_for
from apps.documents.models import Document
from apps.documents.services import receive_file
from apps.documents.storage import read_object
from apps.audit.services import record
from apps.notifications.services import notify_owners, notify_office
from apps.businesses.models import Business
from core.tenancy import current_scope
from .models import Deliverable, Version, Submission, PDF_REVIEW_VERSION
from .extraction import AI_TEXT_LIMIT, FIRST_SHEET, extract_text, extract_workbook, inspect_pdf

# Videos and pictures in the client's folder: no words for the checks or the AI to read, so a
# person watches each one before it is published.
MEDIA = ("image/", "video/")


def readable_versions(user, member, versions):
    """Those of `versions` this person may read now: the reports right, the deliverable's right, and the rule for its
    file, which is as private as the messages it travels in. A report sent in a payroll-only message
    kept showing its summary and figures to people without payroll; titles reached people without reports."""
    from apps.messaging.models import Message
    from apps.messaging.services import is_visible

    if "reports" not in member.rights:
        return []
    versions = [v for v in versions if v.deliverable.right in member.rights]
    carried = {}
    for message in Message.objects.filter(document_id__in={v.document_id for v in versions}):
        carried.setdefault(message.document_id, []).append(message)
    return [
        v
        for v in versions
        if not carried.get(v.document_id) or any(is_visible(member, user, m) for m in carried[v.document_id])
    ]


def current_version(user, member, version):
    """For the banner on an older version: the version of the same report that holds now, when this person may read it
    and its file is still on the server (else None), and whether any version holds at all."""
    current = list(
        Version.objects.filter(deliverable_id=version.deliverable_id, status="published").select_related(
            "deliverable", "document"
        )
    )
    opens = [v for v in readable_versions(user, member, current) if not v.document.purged_at]
    return next(iter(opens), None), bool(current)


def office_opens(member, user, item, carried):
    """Whether this member of staff opens a submission or version (office/publish/): the deliverable's right and, where
    its file travels in messages (`carried`), one they may read. Its notices reach them alone."""
    from apps.messaging.services import is_visible

    return item.deliverable.right in member.rights and (
        not carried or any(is_visible(member, user, m) for m in carried)
    )


def notify_submission(submission, event_key, action_text):
    """Tells the office of a submission that waits for a person: those who open it."""
    from apps.messaging.models import Message

    carried = list(Message.objects.filter(document_id=submission.document_id))
    notify_office(
        event_key,
        action_text,
        deep_link(submission.business_id, f"office/publish/{submission.id}/"),
        lambda member: office_opens(member, member.person, submission, carried),
    )


def media_reports(documents):
    """{document id: the report it speaks or shows} for generated narrations and videos among `documents`: once
    approved they hang on the version, before that on the job that made them."""
    from django.db.models import Q
    from apps.ai_jobs.models import AIJob

    ids = {d.id for d in documents if d.source == "worker"}
    if not ids:
        return {}
    found = {}
    for version in Version.objects.select_related("deliverable").filter(
        Q(audio_id__in=ids) | Q(video_id__in=ids)
    ):
        found.update({doc_id: version for doc_id in (version.audio_id, version.video_id) if doc_id in ids})
    made = dict(
        AIJob.objects.filter(
            output_document_id__in=ids - set(found), kind__in=["narrate", "video"]
        ).values_list("output_document_id", "subject_id")
    )
    reports = Version.objects.select_related("deliverable").in_bulk(set(made.values()))
    found.update(
        {doc_id: reports[version_id] for doc_id, version_id in made.items() if version_id in reports}
    )
    return found


def media_refused(user, member, documents):
    """The ids among `documents` of generated media whose report this person may not read now. A narration speaks the
    report, so it is as private as the report."""
    reports = media_reports(documents)
    readable = {
        v.id
        for v in readable_versions(
            user, member, [v for v in reports.values() if v.status in {"published", "superseded"}]
        )
    }
    return {doc_id for doc_id, version in reports.items() if version.id not in readable}


# What names a submission, kept once its file left the server (forget_words): enough to recognise a retry.
NAMING = ("title", "source_ref", "period", "afm", "sha256", "idempotency_key", "category", "kind")


def _purged_script_receipt(checks):
    """Keep content-free check results, never the envelope's unsupported amount tokens."""
    retained = ("ok", "errors", "sha256", "envelope_sha256", "review_required", "pdf_review_version")
    return {key: checks[key] for key in retained if key in checks}


def _purged_version_receipt(checks):
    return (
        {**checks, "scripted": _purged_script_receipt(checks.get("scripted", {}))}
        if "scripted" in checks
        else checks
    )


def scrub_purged_checks(apply=False):
    """One tenant's already-purged receipts, for the explicit, repeatable maintenance command."""
    changed = 0
    for model, field, clean in (
        (Submission, "script_checks", _purged_script_receipt),
        (Version, "checks", _purged_version_receipt),
    ):
        fields = ("id", field, "withdrawal_note_enc") if model is Version else ("id", field)
        for row in (
            model.objects.filter(document__purged_at__isnull=False).values(*fields).iterator(chunk_size=200)
        ):
            kept = clean(row[field])
            updates = {field: kept} if kept != row[field] else {}
            if model is Version and row["withdrawal_note_enc"]:
                updates["withdrawal_note_enc"] = b""
            if updates:
                changed += 1
                if apply:
                    model.objects.filter(id=row["id"]).update(**updates)
    return changed


def forget_words(document_id, now):
    """When a file leaves the server (relay.purge): the words that went with it go too, its versions' summary, change
    note, withdrawal reason and narration script, and its submissions' other details, numbers and review note. What
    names a submission stays, so the same call again is still answered with it (submit)."""
    for version in Version.objects.filter(document_id=document_id).values("id", "checks"):
        Version.objects.filter(id=version["id"]).update(
            summary_enc=b"",
            change_note_enc=b"",
            withdrawal_note_enc=b"",
            script_enc=b"",
            checks=_purged_version_receipt(version["checks"]),
            updated_at=now,
        )
    for item in Submission.objects.filter(document_id=document_id):
        try:
            named = {key: value for key, value in _metadata(item).items() if key in NAMING}
        except Exception:
            named = {}
        item.metadata_enc = encrypt_text(
            json.dumps(named, ensure_ascii=False), "submission", item.business_id, item.id
        )
        item.figures_enc = b""
        item.review_note_enc = b""
        # The period's figures that waited with it, and the digest that names the set it came with.
        item.month_enc, item.month_key = b"", ""
        item.script_checks = _purged_script_receipt(item.script_checks)
        item.save(
            update_fields=[
                "metadata_enc",
                "figures_enc",
                "review_note_enc",
                "month_enc",
                "month_key",
                "script_checks",
                "updated_at",
            ]
        )


def submit(upload, metadata, actor=None, source="api", auto_publish=False):
    needed = {"title", "source_ref", "period", "afm", "sha256", "idempotency_key"}
    if not needed <= set(metadata):
        raise DomainError("publication_metadata_incomplete")
    # Text, and no longer than the columns that keep it: a longer reference or key was a server error.
    if (
        any(not isinstance(metadata[k], str) for k in needed)
        or len(metadata["title"]) > 220
        or len(metadata["source_ref"]) > 160
        or len(metadata["idempotency_key"]) > 180
    ):
        raise DomainError("invalid_publication_metadata")
    period(metadata["period"])
    afm(metadata["afm"])
    previous = Submission.objects.filter(idempotency_key=metadata["idempotency_key"]).first()
    if previous:
        original = json.loads(
            decrypt_text(previous.metadata_enc, "submission", previous.business_id, previous.id) or "{}"
        )
        sent = metadata
        if (
            previous.document.purged_at
        ):  # its file left with its words (forget_words): compared on what names it
            original, sent = (
                {key: value for key, value in m.items() if key in NAMING} for m in (original, metadata)
            )
        if canonical(original) != canonical(sent):
            raise DomainError("idempotency_conflict", status=409)
        if (
            previous.expected_sha256 != metadata["sha256"]
            or previous.period != metadata["period"]
            or previous.expected_afm != metadata["afm"]
            or previous.deliverable.source_ref != metadata["source_ref"]
        ):
            raise DomainError("idempotency_conflict", status=409)
        return previous, False
    business = Business.objects.get(id=current_scope().business_id)
    if business.afm != metadata["afm"]:
        raise DomainError("business_identifier_mismatch", status=409)
    if str(getattr(getattr(upload, "staged", upload), "mime", "")).startswith("audio/"):
        # A recording is a voice note, sent in the client's messages, never a deliverable.
        raise DomainError(
            "voice_notes_go_in_messages",
            "Τα φωνητικά στέλνονται από τα μηνύματα του πελάτη, όχι ως αναφορά.",
            409,
        )
    category = str(metadata.get("category") or "report")[:80]
    # The bank folder: what a client asked for the bank, apart from the monthly deliverables.
    bank = category == "bank" or metadata.get("kind") == "bank"
    right = "payroll" if category == "payroll" else "reports"
    if actor:
        membership_for(actor, right, office=True)
    document = receive_file(
        upload,
        actor,
        source,
        right,
        "bank" if bank else str(metadata.get("kind") or "report")[:40],
        metadata["period"],
    )
    deliverable, created = Deliverable.objects.get_or_create(
        source_ref=metadata["source_ref"],
        defaults={"title": metadata["title"], "category": "bank" if bank else category, "right": right},
    )
    if deliverable.right != right:
        raise DomainError("cannot_change_deliverable_right", status=409)
    if not created:
        # One overtaken before publish() retired such entries would be this file's duplicate in the checks.
        retire_overtaken(deliverable.id)
    item = Submission.objects.create(
        document=document,
        deliverable=deliverable,
        period=metadata["period"],
        expected_afm=metadata["afm"],
        expected_sha256=metadata["sha256"],
        idempotency_key=metadata["idempotency_key"],
        source=source,
        auto_publish=auto_publish,
        # The client's next number, under the lock every write of the client holds (core.http): the order the
        # deliveries came in, which their times cannot always tell.
        sequence=(Submission.objects.aggregate(n=Max("sequence"))["n"] or 0) + 1,
    )
    item.metadata_enc = encrypt_text(
        json.dumps(metadata, ensure_ascii=False), "submission", item.business_id, item.id
    )
    item.save(update_fields=["metadata_enc"])
    record("publication.received", item.id, actor)
    return item, True


def scan_inputs(document):
    """In a (short) tenant transaction: what prepare_scan needs about each submission waiting on this file."""
    out = []
    for submission in Submission.objects.filter(document=document, status="received"):
        try:
            metadata = _metadata(submission)
        except Exception:
            metadata = None
        out.append(
            {
                "id": str(submission.id),
                "metadata": metadata,
                "afm": submission.expected_afm,
                "period": submission.period,
                "sha256": submission.expected_sha256,
            }
        )
    return out


def prepare_scan(document, raw, inputs):
    """Slow part of scan finalisation, with NO transaction open: extract the text, check the bytes against
    what each submission of `inputs` expects (scan_inputs, read before; a submission never changes it) and parse any
    numbers export. after_scan applies the result under the business lock."""
    prepared = {}
    for submission in inputs:
        entry = {"text": "", "figures": None, "error": "", "review": [], "errors": [], "digest": ""}
        try:
            metadata = submission["metadata"]
            if metadata is None:
                raise DomainError("metadata_unreadable")
            media = document.mime.startswith(MEDIA)
            xlsx_rows = None
            extension = document.name.rsplit(".", 1)[-1].lower()
            if media:
                entry["text"] = ""
                entry["review"] = ["media_review"]
            elif document.mime == "application/pdf":
                # Single PdfReader pass for scanned detection, text/OCR extraction, and review reasons.
                entry["text"], _words, _scanned, entry["review"] = inspect_pdf(raw)
                entry["pdf_review_version"] = PDF_REVIEW_VERSION
            elif (
                document.mime.endswith("spreadsheetml.sheet")
                and extension == "xlsx"
                and metadata.get("mapping")
            ):
                mapping = metadata["mapping"]
                sheet_name = FIRST_SHEET
                if isinstance(mapping, dict) and "sheet" in mapping:
                    sheet_name = mapping["sheet"]
                entry["text"], xlsx_rows = extract_workbook(raw, sheet_name=sheet_name)
                entry["review"] = []
            else:
                entry["text"] = extract_text(raw, document.mime)
                # Content the text checks cannot read needs a person to review the rendered page.
                entry["review"] = html_review_reasons(raw) if document.mime == "text/html" else []
            checks = check_publication(
                raw,
                document.name,
                entry["text"],
                submission["afm"],
                submission["period"],
                submission["sha256"],
            )
            # A video's name that names another client or period still stops it; one that names none is the
            # watching person's to judge.
            entry["errors"] = [
                e for e in checks.errors if not (media and e in ("afm_missing", "period_missing"))
            ]
            entry["digest"] = checks.digest
            if metadata.get("mapping"):
                from apps.numbers import importers

                if metadata.get("numbers_source", "automation") not in {"epsilon", "automation"}:
                    raise DomainError("invalid_numbers_source")
                if extension == "xlsx" and xlsx_rows is not None:
                    entry["figures"] = importers.parse_export_xlsx_rows(
                        xlsx_rows,
                        metadata["mapping"],
                        submission["afm"],
                        submission["period"],
                    )
                else:
                    entry["figures"] = importers.parse_export(
                        raw,
                        extension,
                        metadata["mapping"],
                        submission["afm"],
                        submission["period"],
                    )
        except DomainError as e:
            entry["error"] = (
                e.code
            )  # the office sees why (a locked PDF, an embedded object, another business's export)
        except Exception:
            entry["error"] = "extraction_or_integrity_failed"
        prepared[submission["id"]] = entry
    return {"sha256": document.sha256, "submissions": prepared}


def after_scan(document, prepared):
    if prepared["sha256"] != document.sha256:
        raise DomainError("stored_file_integrity_failure", status=409)
    for submission in Submission.objects.select_for_update().filter(document=document, status="received"):
        try:
            entry = prepared["submissions"].get(str(submission.id))
            if not entry or entry["error"]:
                raise DomainError(entry["error"] if entry else "extraction_or_integrity_failed")
            text = entry["text"]
            document.text_enc = encrypt_text(text, "document-text", document.business_id, document.id)
            document.save(update_fields=["text_enc"])
            if entry["figures"] is not None:
                submission.figures_enc = encrypt_text(
                    json.dumps(entry["figures"], ensure_ascii=False, default=str),
                    "submission-figures",
                    submission.business_id,
                    submission.id,
                )
            # Sending an older report of this deliverable again is the way back to it (_later_published): a copy still
            # in the checks, still current, or another deliverable's is the duplicate. On the file's own shelf, and
            # while that copy is still on the server: a report may also go to the bank folder, and one whose 30 days
            # passed is sent again when the client asks for it.
            same = Submission.objects.filter(
                expected_sha256=document.sha256,
                status__in=["published", "ready", "awaiting_ai"],
                document__purged_at__isnull=True,
                document__withdrawn=False,
            )
            same = (
                same.filter(document__kind="bank")
                if document.kind == "bank"
                else same.exclude(document__kind="bank")
            )
            candidates = same.exclude(id=submission.id).exclude(
                deliverable_id=submission.deliverable_id, version__status="superseded"
            )
            duplicate = any(
                not (other.deliverable_id == submission.deliverable_id and overtaken(other))
                for other in candidates
            )
            envelope = publication_envelope(submission.expected_sha256, _metadata(submission))
            errors = (
                entry["errors"]
                + (["duplicate"] if duplicate else [])
                + check_envelope(envelope, submission.expected_afm)
            )
            review = list(entry["review"])
            if len(text) > AI_TEXT_LIMIT:
                review.append("text_beyond_ai_limit")
            missing = unsupported_amounts(
                envelope, text
            )  # An amount in the words that the file does not hold
            if missing:
                review.append("amounts_not_in_document")
            submission.script_checks = {
                "ok": not errors,
                "errors": errors,
                "sha256": entry["digest"],
                "envelope_sha256": envelope_digest(envelope),
                "review_required": review,
                "unsupported_amounts": missing[:20],
            }
            if document.mime == "application/pdf":
                submission.script_checks["pdf_review_version"] = entry.get("pdf_review_version")
        except DomainError as e:
            submission.script_checks = {"ok": False, "errors": [e.code]}
        except Exception:
            submission.script_checks = {"ok": False, "errors": ["extraction_or_integrity_failed"]}
        if not submission.script_checks["ok"]:
            submission.status = "exception"
            submission.save()
            from apps.businesses.services import raise_alert

            raise_alert(
                "publication_exception",
                "submission",
                submission.id,
                ",".join(submission.script_checks["errors"]),
            )
            notify_submission(
                submission,
                f"publication-exception:{submission.id}",
                "Ελέγξτε την αναφορά που σταμάτησε στους ελέγχους δημοσίευσης.",
            )
            continue
        unread = next(
            (
                kind
                for kind in ("media", "scanned")
                if f"{kind}_review" in submission.script_checks["review_required"]
            ),
            None,
        )
        if _later_published(submission):
            # A newer version of this deliverable published while this file was still being checked: retire it
            # before creating a review alert or an AI job that would lead only to a 409.
            submission.status = "superseded"
            if unread:
                submission.ai_checks = {"skipped": unread}
            submission.save()
            continue
        if unread:
            # Nothing for the AI to read: ready for the person who looks at it, and never published on its own.
            submission.status = "ready"
            submission.ai_checks = {"skipped": unread}
            submission.save()
            from apps.businesses.services import raise_alert

            raise_alert("publication_review", "submission", submission.id, f"{unread}_review")
            notify_submission(
                submission,
                f"publication-review:{submission.id}",
                "Δείτε το βίντεο ή την εικόνα πριν από τη δημοσίευση."
                if unread == "media"
                else "Δείτε το έγγραφο πριν από τη δημοσίευση: είναι εικόνα χωρίς κείμενο.",
            )
            continue
        if not wanted_check():
            _to_a_person(submission)
            continue
        submission.status = "awaiting_ai"
        submission.save()
        _check(submission, document, envelope)


def backfill_figures(business_id, limit=20):
    """Upgrade path: numbers submissions that passed scanning before figures were cached at scan time (Round 2),
    or whose figures were read by an earlier parser and emptied by the upgrade (publishing 0007: F1), have no
    figures_enc, and publication refuses them. Parse outside the lock, store under it, per submission. A file the
    parser refuses stops as one sent today does, with its reason for the office. One that
    cannot be read just now is left as it is: publication keeps refusing, the stalled alert shows it, and it does
    not block later submissions in the same pass."""
    from core.tenancy import tenant_context
    from apps.audit.services import lock_audit_chain
    from apps.numbers.importers import parse_export

    with tenant_context(business_id):
        # Filtered before the limit: twenty older files without a mapping hid every later one.
        # Scan beyond `limit` so transiently unreadable files at the front never starve later ones.
        pending = [
            s
            for s in (
                Submission.objects.select_related("document")
                .filter(status__in=["awaiting_ai", "ready"], figures_enc=b"")
                .order_by("created_at")
            )
            if _metadata(s).get("mapping")
        ]
    done = 0
    handled = 0
    for submission in pending:
        if handled >= limit:
            break
        refused = None
        try:
            raw = read_object(submission.document)  # storage I/O: no transaction open
            metadata = _metadata(submission)
            figures = parse_export(
                raw,
                submission.document.name.rsplit(".", 1)[-1].lower(),
                metadata["mapping"],
                submission.expected_afm,
                submission.period,
            )
            sealed = encrypt_text(
                json.dumps(figures, ensure_ascii=False, default=str),
                "submission-figures",
                submission.business_id,
                submission.id,
            )
        except DomainError as error:
            refused = error.code  # the file itself, under the rule of now
        except Exception:
            continue
        with tenant_context(business_id):
            lock_audit_chain()
            waiting = Submission.objects.select_for_update(of=("self",)).filter(
                id=submission.id, figures_enc=b"", status__in=["awaiting_ai", "ready"]
            )
            if not refused:
                updated = waiting.update(figures_enc=sealed)
                done += updated
                handled += updated
                continue
            item = waiting.first()
            if item is None:
                continue
            item.script_checks = {**item.script_checks, "ok": False, "errors": [refused]}
            item.status = "exception"
            item.save()
            from apps.businesses.services import raise_alert

            raise_alert("publication_exception", "submission", item.id, refused)
            notify_submission(
                item,
                f"publication-exception:{item.id}",
                "Ελέγξτε την αναφορά που σταμάτησε στους ελέγχους δημοσίευσης.",
            )
            handled += 1
    return done


def _to_a_person(submission):
    """This installation runs no AI (AI_KINDS): the person who publishes is the check, with the same rendered review and
    written note as for a file the AI cannot read. Never published on its own."""
    from apps.businesses.services import raise_alert

    submission.status = "ready"
    submission.ai_checks = {"skipped": "ai_off"}
    submission.save()
    raise_alert("publication_review", "submission", submission.id, "ai_off_review")
    notify_submission(
        submission,
        f"publication-review:{submission.id}",
        "Ελέγξτε την αναφορά πριν από τη δημοσίευση.",
    )


def release_unchecked():
    """In the sweep, under the business lock: the reports that waited for the AI check when it was switched off go to a
    person, as every report does without it. They stayed «Ελέγχεται», and no button moved them. Returns how many."""
    if wanted_check():
        return 0
    moved = 0
    for submission in Submission.objects.select_for_update(of=("self",)).filter(status="awaiting_ai"):
        if _later_published(submission):
            submission.status = "superseded"
            submission.save()
        else:
            _to_a_person(submission)
        moved += 1
    return moved


def wanted_check():
    """Whether this installation runs the AI check before publication (settings.AI_KINDS)."""
    from django.conf import settings

    return "publication_check" in settings.AI_KINDS


def requeue_check(submission):
    """Office retry of a stalled DGX check: a fresh job for the same envelope, unless one is still pending."""
    from apps.ai_jobs.models import AIJob

    if submission.status != "awaiting_ai":
        raise DomainError("publication_check_stale", status=409)
    if not wanted_check():
        release_unchecked()
        return None
    if AIJob.objects.filter(
        kind="publication_check", subject_id=submission.id, status__in=["queued", "leased"]
    ).exists():
        raise DomainError("check_still_pending", status=409)
    document = submission.document
    envelope = publication_envelope(submission.expected_sha256, _metadata(submission))
    if envelope_digest(envelope) != submission.script_checks.get("envelope_sha256"):
        raise DomainError("publication_envelope_changed", status=409)
    # Restart the 2-hour stall clock so the next sweep does not immediately re-alert while the new job runs.
    submission.save(update_fields=["updated_at"])
    return _check(submission, document, envelope)


def _check(submission, document, envelope):
    """The DGX check's job, the first and any retry alike."""
    from apps.ai_jobs.services import enqueue

    return enqueue(
        "publication_check",
        "submission",
        submission.id,
        {
            "document_id": str(document.id),
            "file_name": document.name,
            "expected_afm": submission.expected_afm,
            "expected_period": submission.period,
            "source_sha256": document.sha256,
            "envelope": envelope,
            "envelope_sha256": envelope_digest(envelope),
        },
        source_snapshot={str(document.id): document.sha256},
    )


def _metadata(submission):
    return json.loads(
        decrypt_text(submission.metadata_enc, "submission", submission.business_id, submission.id) or "{}"
    )


def publication_title(submission):
    """The title this submission publishes, as the person approving it must see it."""
    return str(_metadata(submission).get("title") or submission.deliverable.title)


def _envelope_still_matches(item):
    """The approved envelope digest must still describe the stored file and metadata."""
    expected = item.script_checks.get("envelope_sha256")
    return (
        bool(expected)
        and envelope_digest(publication_envelope(item.expected_sha256, _metadata(item))) == expected
    )


def _later_published(item):
    """A submission received after this one was published as the report of the same deliverable: the
    business lock orders the writes, not the files, so a late check must not bring back the older file. Sending
    the older file again is the deliberate way back. The order holds whatever became of the later report since: when
    the office withdrew a correction, the file it had corrected, still in its checks, was published in its place, and
    the client was told of a new report. A later file that never passed its checks was
    never published and overtakes nothing. "After" is by the deliveries' numbers (Submission.sequence), never by
    their times: of two received in one instant, or the second under a clock set a second back, the older file's
    late check was published over the correction."""
    return Submission.objects.filter(
        deliverable_id=item.deliverable_id,
        status="published",
        sequence__gt=item.sequence,
    ).exists()


REPORT_NOT_FOUND = (
    "Τα νούμερα αναφέρουν αναφορά που δεν έχει σταλεί για αυτή την περίοδο: στείλτε πρώτα το αρχείο της."
)


def figures_place(item):
    """Where a delivery stands for the figures that came with it (numbers.save_month): "published" while it is the
    client's current report and still on the server, "pending" while it is in its checks and nothing later overtook
    it, and otherwise why its figures are not saved: "superseded" (a later report of the deliverable took its place,
    before or after it was published), "withdrawn" (the office withdrew it), "gone" (its file left the server after
    30 days, so a retry must never write figures over a newer period) or "rejected" (its checks stopped it)."""
    if item.document.withdrawn:
        return "withdrawn"
    if item.status == "published":
        state = item.version.status if item.version_id else "rejected"
        if state == "published" and item.document.purged_at:
            return "gone"
        return state if state in {"published", "superseded", "withdrawn"} else "rejected"
    if item.document.purged_at:
        return "gone"
    if item.status in {"received", "awaiting_ai", "ready"}:
        return "superseded" if _later_published(item) else "pending"
    return "superseded" if item.status == "superseded" else "rejected"


def report_of(sha256, period, delivery=None):
    """Under the client's lock, for figures that arrive with the report they were read from (numbers.save_month): the
    exact delivery they came with, its row locked. Named by `delivery`, the id the file's sending was answered with:
    it must be a report of this period with this file (never a bank-folder copy). Without it, found among the client's
    deliveries of that file for the period: the current report first, then one still in its checks, then the newest
    that was published once, then the newest of the rest; among equals, the latest received.

    The file's digest alone once chose the newest delivery of it, whatever had become of it: a copy of a replaced
    report, sent again and refused as a duplicate, stood for that report, nothing later was found beside it, and the
    replaced report's figures were saved over the correction's."""
    mine = (
        Submission.objects.select_for_update(of=("self",))
        .filter(expected_sha256=sha256, period=period)
        .exclude(document__kind="bank")
        .select_related("version", "document")
    )
    if delivery is not None:
        found = mine.filter(id=delivery).first()
    else:
        rank = {"published": 0, "pending": 1}
        found = min(
            mine.order_by("-sequence"),
            key=lambda item: (rank.get(figures_place(item), 2 if item.version_id else 3), -item.sequence),
            default=None,
        )
    if found is None:
        raise DomainError("report_not_found", REPORT_NOT_FOUND, 409)
    return found


def standing(item):
    """A delivery's state as the office's systems are answered: the submission's own while it is in the checks, and
    its report's once published (`published`, `superseded` by a correction, `withdrawn`). A delivery sent again under
    its key was answered `published` long after a correction had replaced it."""
    if item.status == "published" and item.version_id:
        return item.version.status
    return item.status


def unreachable(item):
    """Whether a delivery sent again under its key is no way to its report any more, and nothing stands in its place:
    its file left the server (its 30 days passed), the office withdrew it, or a later report replaced it and was
    itself withdrawn since, so the client reads no report of this deliverable. The office's systems are told so
    (`gone`) and send the file again under a new key, as the form does by itself (core/views.py _delivery_key).
    Answered only `superseded`, the office's connector called such a report "replaced by a newer one", counted it as
    delivered and had no way to bring it back."""
    if item.document.purged_at or item.document.withdrawn:
        return True
    return (
        standing(item) == "superseded"
        and not Version.objects.filter(deliverable_id=item.deliverable_id, status="published").exists()
    )


def overtaken(item):
    """A report that never became current and no longer can: its checks ended after a later one was published, it is
    still being checked after a later one was published, or it still waits for a person's yes that publish() will
    refuse. Sending its file again is a new delivery, the way back to it (core/views.py _delivery_key)."""
    return item.status == "superseded" or (
        item.status in {"received", "awaiting_ai", "ready"} and _later_published(item)
    )


def retire_overtaken(deliverable_id):
    """Under the business lock: reports of this deliverable that waited for a person's yes when a later one was
    published are retired, as one whose checks end late is (after the AI check). Such a report stayed «έτοιμο»,
    «Έγκριση» on it answered 409 every time, and its file sent again was answered with that same entry instead of the
    way back to it. Its review alert closes with it (businesses._still_open)."""
    for waiting in Submission.objects.select_for_update(of=("self",)).filter(
        deliverable_id=deliverable_id, status="ready"
    ):
        if _later_published(waiting):
            waiting.status = "superseded"
            waiting.save()


def check_receipt(result):
    """What is kept of the AI check: its verdict, the identifiers it confirmed and a digest of its evidence, never the
    evidence itself, which quotes the file and outlived the file's purge in plain text. The receipt
    passes ai_publication_matches exactly when the result did."""
    import re

    def token(value, shape):  # kept only in its own shape: a rejected answer's "period" could quote the file
        return value if isinstance(value, str) and re.fullmatch(shape, value) else None

    sha256 = r"[0-9a-f]{64}"
    conflicts = result.get("conflicts")
    return {
        "confirmed": result.get("confirmed") is True,
        "afm": token(result.get("afm"), r"\d{9}"),
        "period": token(result.get("period"), r"20\d{2}(-(0[1-9]|1[0-2]|Q[1-4]))?"),
        "source_sha256": token(result.get("source_sha256"), sha256),
        "envelope_confirmed": result.get("envelope_confirmed") is True,
        "envelope_sha256": token(result.get("envelope_sha256"), sha256),
        "evidence": "sha256:" + digest(canonical(result["evidence"])) if result.get("evidence") else "",
        "conflicts": len(conflicts) if isinstance(conflicts, list) else int(bool(conflicts)),
    }


def _ai_exception_detail(item):
    """Why the AI check stopped a publication, for the office's alert: codes, never content. Each says only what
    the receipt shows. Another AFM or period is named when the AI read one and it differs, never when it found none
    (the receipt keeps None then); the scripted check's own codes are not borrowed, their words speak of the file's
    name. The words beside the file are a second question of the check and have their own code."""
    if item.document.scan_state != "clean":
        return "scan_pending" if item.document.scan_state == "quarantined" else "file_rejected"
    if item.document.sha256 != item.expected_sha256:
        return "stored_file_integrity_failure"
    if not _envelope_still_matches(item):
        return "envelope_changed"
    receipt = item.ai_checks or {}
    reasons = []
    if receipt.get("conflicts"):
        reasons.append("ai_conflicts")
    if receipt.get("afm") and receipt["afm"] != item.expected_afm:
        reasons.append("ai_afm_mismatch")
    if receipt.get("period") and receipt["period"] != item.period:
        reasons.append("ai_period_mismatch")
    if not reasons and not receipt.get("confirmed"):
        reasons.append("ai_unconfirmed")
    if not receipt.get("envelope_confirmed"):
        reasons.append("ai_words_unconfirmed")
    return ",".join(reasons) or "check_failed"


def apply_check(submission_id, result):
    item = Submission.objects.select_for_update(of=("self",)).select_related("document").get(id=submission_id)
    if item.status != "awaiting_ai":
        raise DomainError("publication_check_stale", status=409)
    item.ai_checks = check_receipt(result)
    if _later_published(item):
        # Before the verdict is read: a report a later one overtook can no longer be published, so a check that
        # failed on it is nobody's to look at (no alert, no notice), as one that passed is.
        item.status = "superseded"
        item.save()
        return item
    if (
        item.document.scan_state != "clean"
        or item.document.sha256 != item.expected_sha256
        or not _envelope_still_matches(item)
        or not ai_publication_matches(
            result,
            item.expected_afm,
            item.period,
            item.document.sha256,
            item.script_checks.get("envelope_sha256"),
        )
    ):
        item.status = "exception"
        item.save()
        from apps.businesses.services import raise_alert

        raise_alert("publication_exception", "submission", item.id, _ai_exception_detail(item))
        notify_submission(
            item,
            f"publication-exception:{item.id}",
            "Ελέγξτε την αναφορά που σταμάτησε στον έλεγχο AI.",
        )
        return item
    item.status = "ready"
    item.save()
    review = item.review_required
    if review:
        # Never automatic: a person opens the rendered page and approves it explicitly.
        from apps.businesses.services import raise_alert

        raise_alert("publication_review", "submission", item.id, ",".join(review))
        notify_submission(
            item,
            f"publication-review:{item.id}",
            "Ελέγξτε την εμφάνιση της αναφοράς πριν από τη δημοσίευση.",
        )
    elif item.auto_publish:
        publish(item.id, None, "Pre-approved source; scripted and DGX checks passed")
    return item


FIGURES_LEFT = (
    "Η νέα αναφορά δημοσιεύθηκε χωρίς νούμερα περιόδου: όσα είχαν έρθει με την προηγούμενη δεν φαίνονται πια "
    "στον πελάτη. Στείλτε τα νούμερά της ή γράψτε τα στα «Νούμερα»."
)
FIGURES_KEPT = (
    "Η αναφορά δημοσιεύθηκε, αλλά τα νούμερα περιόδου που ήρθαν μαζί της διαφέρουν από όσα γράψατε ή "
    "οριστικοποιήσατε εσείς: ο πελάτης βλέπει τα δικά σας. Αν πρέπει να αλλάξουν, διορθώστε τα στα «Νούμερα»."
)
DOWNLOAD_NOTICE = "Νέο αρχείο από το γραφείο στον χώρο σας. Κατεβάστε το μέσα σε 30 ημέρες."
READ_NOTICE = "Νέα αναφορά από το γραφείο στον χώρο σας. Διαβάστε την μέσα σε 30 ημέρες."


def publish(submission_id, actor, note="", rendered_review=False):
    if actor:
        membership_for(actor, office=True)
    note = text(note, 2000, "note_too_long")
    item = Submission.objects.select_for_update(of=("self",)).select_related("document").get(id=submission_id)
    deliverable = Deliverable.objects.select_for_update().get(id=item.deliverable_id)
    if actor:
        membership_for(actor, deliverable.right, office=True)
    review = item.review_required
    # A video, a picture or a PDF of pictures skipped the AI check (after_scan): the person's review below stands in.
    media = (
        item.ai_checks == {"skipped": "media"}
        and "media_review" in review
        and item.document.mime.startswith(MEDIA)
    )
    scanned = (
        item.ai_checks == {"skipped": "scanned"}
        and "scanned_review" in review
        and item.document.mime == "application/pdf"
    )
    # No AI on this installation: the person's review stands in, whatever the file's kind (review_required).
    ai_off = item.ai_checks == {"skipped": "ai_off"} and "ai_off_review" in review
    if (
        item.status != "ready"
        or not item.script_checks.get("ok")
        or not _envelope_still_matches(item)
        or not (
            media
            or scanned
            or ai_off
            or ai_publication_matches(
                item.ai_checks,
                item.expected_afm,
                item.period,
                item.document.sha256,
                item.script_checks.get("envelope_sha256"),
            )
        )
        or item.document.scan_state != "clean"
        or item.document.withdrawn
    ):
        raise DomainError("publication_not_ready", status=409)
    if _later_published(item):
        raise DomainError(
            "publication_out_of_order",
            "Υπάρχει ήδη νεότερη έκδοση αυτής της αναφοράς. "
            "Στείλτε ξανά το αρχείο αν πρέπει να την αντικαταστήσει.",
            409,
        )
    if review and not (actor and rendered_review and note.strip()):
        # Active or embedded content: only a person who reviewed the rendered page, with a note.
        raise DomainError("rendered_review_required", status=409)
    # No storage read here (it would run under the business lock): the bytes were verified against the expected
    # hash at scan time, objects are write-once, and every later read re-verifies AEAD and SHA-256.
    number = (Version.objects.filter(deliverable=deliverable).aggregate(n=Max("number"))["n"] or 0) + 1
    Version.objects.filter(deliverable=deliverable, status="published").update(status="superseded")
    metadata = _metadata(item)
    version = Version(
        deliverable=deliverable,
        document=item.document,
        number=number,
        period=item.period,
        status="published",
        title=metadata["title"],
        publisher=actor,
        published_at=timezone.now(),
        checks={"scripted": item.script_checks, "ai": item.ai_checks},
    )
    version.business_id = item.business_id
    version.summary_enc = encrypt_text(
        metadata.get("summary", ""), "version-summary", item.business_id, version.id
    )
    version.change_note_enc = encrypt_text(
        metadata.get("change_note", ""), "version-change-note", item.business_id, version.id
    )
    version.save()
    from apps.numbers.services import import_published

    import_published(item, version)
    # updated_at too: the file is offered again (its envelope names scripts_approved), for 30 days from now.
    Document.objects.filter(id=item.document_id).update(
        published=True,
        scripts_approved="active_script" in review,
        relay_from=timezone.now(),
        updated_at=timezone.now(),
    )
    item.version = version
    item.status = "published"
    item.review_note_enc = encrypt_text(note, "submission-review-note", item.business_id, item.id)
    item.save()
    from apps.numbers.services import apply_held, leave_with

    if apply_held(item) == "kept":  # the period's figures that came with it show with it, never before
        # ...unless the office typed or marked final others for the period: those stay, and the office is told
        # that the client reads them beside this report (the send had answered "pending": reading of round four).
        notify_submission(item, f"figures-kept:{item.id}", FIGURES_KEPT)
    # And those that came with a report this one replaces do not stay beside it: with no figures of its own (the call
    # that carried them never arrived), the first page showed the replaced report's.
    # Of its own period only: a deliverable an office's system uses for every month keeps the earlier months' figures.
    replaced = Submission.objects.filter(deliverable_id=deliverable.id, period=item.period).exclude(
        id=item.id
    )
    if leave_with(replaced.values("id"), "report_replaced"):
        notify_submission(item, f"figures-left:{item.id}", FIGURES_LEFT)
    retire_overtaken(
        deliverable.id
    )  # earlier ones still waiting for a yes: this one is the current report now
    from apps.approvals.services import retire_replaced, tell_ended

    ended = retire_replaced(deliverable.id)  # and nobody is asked to agree to the version it replaced
    if ended:
        tell_ended(ended, version.id, item.business_id)  # the office asks again for this version itself
    record(
        "publication.published",
        version.id,
        actor,
        {"version": number, "rendered_review": review},
        "person" if actor else "automation",
    )
    if item.document.kind == "bank":
        # A web page is read in the app, never downloaded.
        notify_owners(
            f"publication:{version.id}",
            "Νέα σελίδα στον τραπεζικό σας φάκελο. Διαβάστε τη μέσα σε 30 ημέρες."
            if item.document.mime == "text/html"
            else "Νέο αρχείο στον τραπεζικό σας φάκελο. Κατεβάστε το μέσα σε 30 ημέρες.",
            deep_link(item.business_id, "documents/bank/"),
            "reports",
            deliverable.right,
        )
    else:
        # The owner hears of every new file, to download it: a page is read in the app instead.
        notify_owners(
            f"publication:{version.id}",
            READ_NOTICE if item.document.mime == "text/html" else DOWNLOAD_NOTICE,
            deep_link(item.business_id, f"numbers/{version.id}/"),
            "reports",
            deliverable.right,
        )
    return version


def withdraw(version_id, actor, note):
    """The containment action for a report published by mistake: its pages, files and pending approvals close
    everywhere. The office writes why; only the office reads it."""
    membership_for(actor, office=True)
    note = text(note, 2000, "note_too_long")
    if not note.strip():
        raise DomainError("note_required", "Γράψτε γιατί αποσύρεται.")
    version = (
        Version.objects.select_for_update(of=("self",))
        .select_related("deliverable", "document")
        .get(id=version_id)
    )
    member = membership_for(actor, version.deliverable.right, office=True)
    # Only by someone who may read the report: one a payroll message carries is as private as that message.
    from apps.messaging.models import Message

    if not office_opens(
        member, actor, version, list(Message.objects.filter(document_id=version.document_id))
    ):
        raise DomainError("not_found", status=404)
    if version.status not in {"published", "superseded"}:
        raise DomainError("withdraw_conflict", "Η έκδοση έχει ήδη αποσυρθεί.", 409)
    version.status = "withdrawn"
    version.withdrawn_at = timezone.now()
    # Containment still works after expiry, but cannot reintroduce free text into a purged receipt.
    # publication.withdrawn below retains who/when/version without retaining the reason's content.
    version.withdrawal_note_enc = (
        b""
        if version.document.purged_at
        else encrypt_text(note, "version-withdrawal-note", version.business_id, version.id)
    )
    version.save(update_fields=["status", "withdrawn_at", "withdrawal_note_enc", "updated_at"])
    Document.objects.filter(id__in=[version.document_id, version.audio_id, version.video_id]).update(
        withdrawn=True
    )
    # Its pending approvals can no longer be decided: cancelled, so they neither hold the file nor remind.
    from apps.approvals.services import cancel_unreachable

    cancel_unreachable("withdrawn", [version.document_id, version.audio_id, version.video_id])
    # The period's figures that came with it leave the first page with it: they stayed there after the report they
    # were read from was taken back, "until the office corrects them".
    from apps.numbers.services import leave_with

    leave_with(Submission.objects.filter(version_id=version.id).values("id"), "report_withdrawn", actor)
    record("publication.withdrawn", version.id, actor, {"version": version.number})
    # To the reports list, which everyone told may open.
    notify_owners(
        f"withdrawn:{version.id}",
        "Ελέγξτε την ενημέρωση: προηγούμενη αναφορά έχει αποσυρθεί.",
        deep_link(version.business_id, "numbers/"),
        "reports",
        version.deliverable.right,
    )
    return version
