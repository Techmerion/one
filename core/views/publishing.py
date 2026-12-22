"""Workflow views: publishing."""

from uuid import UUID
from apps.businesses.models import Business
from apps.messaging.models import Message
from apps.publishing.models import Submission
from apps.publishing.models import Version
from core.errors import DomainError
from core.http import endpoint
from core.policy import membership_for
from core.runtime import decrypt_text
from core.runtime import encrypt_text
from core.validation import deep_link
from core.validation import json_object
from core.validation import text
from core.validation import walkthrough_steps
from django.http import Http404
from django.http import JsonResponse
from django.shortcuts import render
from django.utils import timezone
from ._shared import context, input_data, respond


def _visible_submissions(request, submissions):
    """Those whose file this member of staff may see: the deliverable's right and the messages the file travels in."""
    from apps.businesses.models import OfficeAlert
    from apps.publishing.services import publication_title

    visible = _opened(request, submissions)
    awaiting = [row.id for row in visible if row.status == "awaiting_ai"]
    failed_ai = (
        set(
            OfficeAlert.objects.filter(
                kind="publication_stalled",
                detail="dgx_failed",
                resolved_at__isnull=True,
                subject_id__in=awaiting,
            ).values_list("subject_id", flat=True)
        )
        if awaiting
        else set()
    )
    for row in visible:
        row.shown_title = publication_title(row)
        row.shown_status = (
            "withdrawn"
            if row.version_id and row.version.status == "withdrawn"
            else "ai_failed"
            if row.status == "awaiting_ai" and row.id in failed_ai
            else row.status
        )
    return visible


@endpoint("office_publish", office=True)
def office_publish(request, business_id):
    from apps.publishing.services import wanted_check

    return render(
        request,
        "office_publish.html",
        context(
            request,
            business_id,
            "publish",
            submissions=_visible_submissions(
                request,
                Submission.objects.filter(deliverable__right__in=request.membership.rights)
                .select_related("document", "deliverable", "version")
                .order_by("-created_at")[:200],
            ),
            periods=period_choices(),
            current=_opened(request, replaceable(request.membership.rights)[:100]),
            waiting=_waiting(request),
            ai_check=wanted_check(),
            categories=CATEGORIES
            if "payroll" in request.membership.rights
            else {k: v for k, v in CATEGORIES.items() if k != "payroll"},
            chosen=request.GET.get("category") or "report",
        ),
    )


# What the office publishes, as the «Νέα αναφορά» form names it; only payroll changes who may read it, and «Τραπεζικός
# φάκελος» where the client finds it.
CATEGORIES = {
    "report": "Ανάλυση ή αναφορά",
    "vat": "ΦΠΑ",
    "payroll": "Μισθοδοσία",
    "statement": "Οικονομικές καταστάσεις",
    "bank": "Τραπεζικός φάκελος",
    "other": "Άλλο",
}


def period_choices(today=None):
    """The periods a report is for, newest first: fifteen months, this year's and last year's quarters, three years.
    The previous month is the usual one, so the form starts on it."""
    today = today or timezone.localdate()
    months, (year, month) = [], (today.year, today.month)
    for _ in range(15):
        months.append(f"{year}-{month:02d}")
        year, month = (year, month - 1) if month > 1 else (year - 1, 12)
    quarters = [
        f"{y}-Q{q}"
        for y in (today.year, today.year - 1)
        for q in (4, 3, 2, 1)
        if y < today.year or q <= (today.month + 2) // 3
    ]
    return {
        "months": months,
        "quarters": quarters,
        "years": [str(today.year - n) for n in (1, 2, 3)],
        "usual": months[1],
    }


def replaceable_any(rights):
    """As `replaceable`, with the versions already superseded: a form opened before a correction still names one."""
    return Version.objects.filter(
        status__in=["published", "superseded"], deliverable__right__in=rights
    ).select_related("deliverable", "document")


def _opened(request, rows):
    """Those of `rows` (submissions or versions) this member of staff may open (publishing.office_opens)."""
    from apps.publishing.services import office_opens

    rows, carried = list(rows), {}
    for message in Message.objects.filter(document_id__in={row.document_id for row in rows}):
        carried.setdefault(message.document_id, []).append(message)
    return [
        row
        for row in rows
        if office_opens(request.membership, request.user, row, carried.get(row.document_id))
    ]


WAITING = ("received", "awaiting_ai", "ready")


def _waiting(request, **which):
    """The reports sent and not published yet, newest first: in their checks, or waiting for a person's «Δημοσίευση».
    A correction may come before that yes, and without AI every report waits for one."""
    from apps.publishing.services import overtaken, publication_title

    rows = _opened(
        request,
        Submission.objects.filter(
            status__in=WAITING,
            deliverable__right__in=request.membership.rights,
            document__purged_at__isnull=True,
            **which,
        )
        .select_related("deliverable", "document")
        .order_by("-sequence")[:100],
    )
    rows = [row for row in rows if not overtaken(row)]
    for row in rows:
        row.display_title = publication_title(row)
    return rows


def _series_taken(source_ref, but=""):
    """Whether a report stands or waits in this series, whoever may read it, other than the very file `but` (its
    SHA-256): that one is a retry after a lost answer."""
    from apps.publishing.services import overtaken

    return (
        Version.objects.filter(status="published", deliverable__source_ref=source_ref)
        .exclude(document__sha256=but)
        .exists()
    ) or any(
        not overtaken(row)
        for row in Submission.objects.filter(
            status__in=WAITING, deliverable__source_ref=source_ref, document__purged_at__isnull=True
        ).exclude(document__sha256=but)
    )


def replaceable(rights):
    """The client's current reports, newest first: what a correction sent from the «Νέα αναφορά» form can replace."""
    return (
        Version.objects.filter(status="published", deliverable__right__in=rights)
        .select_related("deliverable", "document")
        .order_by("-published_at", "-id")
    )


def _replaced(request, chosen, digest, when, category):
    """The report a correction replaces, as the form named it (`replaces`): the version the page showed as current, or
    the submission it showed waiting. Its series is kept whatever the new title says, so the earlier version is
    superseded and its pending approvals close, and one still waiting can no longer be published over this one.
    A report replaced since is refused, unless this very file is what replaced it (a retry after a lost answer)."""
    from apps.publishing.services import overtaken

    try:
        chosen = UUID(chosen)
    except ValueError:
        chosen = None
    rights = request.membership.rights
    waited = Submission.objects.filter(id=chosen, deliverable__right__in=rights)
    version = next(
        iter(
            _opened(
                request,
                [
                    *replaceable_any(rights).filter(id=chosen),
                    *waited.select_related("deliverable", "document", "version"),
                ],
            )
        ),
        None,
    )
    if version is None:
        raise DomainError("replaced_report_not_found", "Η αναφορά που διορθώνετε δεν βρέθηκε.", 404)
    stands = (
        version.status == "published"
        if isinstance(version, Version)
        else version.version.status == "published"
        if version.version_id
        else not overtaken(version)
    )
    if (
        not stands
        and not Version.objects.filter(
            deliverable_id=version.deliverable_id, status="published", document__sha256=digest
        ).exists()
    ):
        raise DomainError(
            "replaced_report_changed",
            "Η αναφορά που διορθώνετε άλλαξε στο μεταξύ. Ανανεώστε τη σελίδα και επιλέξτε την τρέχουσα έκδοση.",
            409,
        )
    if version.period != when or version.deliverable.category != category:
        raise DomainError(
            "replaced_report_mismatch",
            "Η διόρθωση αφορά την ίδια περίοδο και το ίδιο είδος με την αναφορά που αντικαθιστά.",
            409,
        )
    return version


def _form_metadata(request, data, upload, business_id):
    """The «Νέα αναφορά» form: a title, a period and a kind. The rest is known here:
    the client's AFM, the file's digest as received, and the same title, period and kind make a later file a new
    version of the same deliverable. The same file sent twice is the same submission.

    A new title alone never starts a second current report beside the one it corrects: when the client already has a
    report of this period and kind, current or still waiting to be published, the form says whether this file replaces
    it (`replaces`: that version's or submission's id) or is another report ("new"). Without an answer nothing is
    sent."""
    import hashlib
    from core.validation import period

    title = " ".join(text(data.get("title", ""), 220).split())
    if not title:
        raise DomainError("title_required", "Γράψτε τίτλο.")
    when = period(str(data.get("period", "")))
    category = data.get("category") or "report"
    if category not in CATEGORIES:
        raise DomainError("invalid_category")
    digest = upload.staged.sha256
    source_ref = f"office:{category}:{when}:" + hashlib.sha256(title.lower().encode()).hexdigest()[:16]
    beside = [
        *_opened(
            request,
            replaceable(request.membership.rights).filter(period=when, deliverable__category=category),
        ),
        *_waiting(request, period=when, deliverable__category=category),
    ]
    # The title as the page shows it now: a renamed correction keeps the series of the report it replaced.
    titled = [row for row in beside if " ".join(row.display_title.split()).lower() == title.lower()]
    if len(series := {row.deliverable.source_ref for row in titled}) == 1:
        (source_ref,) = series
    replaces = str(data.get("replaces") or "").strip()
    if replaces and replaces != "new":
        source_ref = _replaced(request, replaces, digest, when, category).deliverable.source_ref
    elif replaces == "new":
        # The title makes the series: a "new" report under a title in use would replace the one it was told apart from.
        if any(row.document.sha256 != digest for row in titled) or _series_taken(source_ref, but=digest):
            raise DomainError(
                "title_in_use",
                "Υπάρχει ήδη αναφορά με αυτόν τον τίτλο για την ίδια περίοδο. Γράψτε άλλο τίτλο, ή επιλέξτε ότι το "
                "αρχείο την αντικαθιστά.",
                409,
            )
    elif category != "bank":  # the bank folder holds separate papers, not versions of one
        beside = [
            row for row in beside if row.deliverable.source_ref != source_ref and not row.document.purged_at
        ]
        if beside and not _series_taken(source_ref):
            raise DomainError(
                "replacement_unclear",
                f"Υπάρχει ήδη αναφορά για αυτή την περίοδο και αυτό το είδος: «{beside[0].display_title}». "
                "Στο πεδίο «Διορθώνει προηγούμενη;» επιλέξτε ποια αντικαθιστά το αρχείο, ή ότι είναι νέα αναφορά.",
                409,
            )
    return {
        "title": title,
        "period": when,
        "category": category,
        "afm": Business.objects.get(id=business_id).afm,
        "sha256": digest,
        "source_ref": source_ref,
        # A series of the office's own systems may have a long name; the key has room for 180 characters.
        "idempotency_key": _delivery_key(
            f"office:{digest}:"
            + (source_ref if len(source_ref) <= 100 else hashlib.sha256(source_ref.encode()).hexdigest())
        ),
        "kind": "bank" if category == "bank" else "report",
    }


def _delivery_key(key):
    """The form's key for a file now. Once the file of the delivery the key names has left the server (its 30 days
    passed, and the client asked the office for it again), the same file from the form is a new delivery, under the key
    and its number, so sending that one twice is still one submission. The folder tool and the office API
    keep their own keys: a file goes once from a folder, and the API sends one again under a new key. The same goes
    for a delivery the checks stopped (the office renamed the file and sends it again) or one no longer current (an
    older report sent again is the way back to it), published once or never: one a correction overtook before it was
    approved was answered with its old entry, which «Έγκριση» refuses. The new
    delivery keeps its own key and number, so sending it twice is still one submission."""
    from apps.publishing.services import overtaken

    number = 1
    while True:
        named = key if number == 1 else f"{key}:{number}"
        earlier = (
            Submission.objects.filter(idempotency_key=named).select_related("document", "version").first()
        )
        if not earlier or not (
            earlier.document.purged_at
            or earlier.status == "exception"
            or earlier.version_id
            and earlier.version.status != "published"
            or overtaken(earlier)
        ):
            return named
        number += 1


@endpoint("submission", office=True)
def submission_detail(request, business_id, object_id):
    item = next(
        iter(
            _visible_submissions(
                request,
                Submission.objects.select_related("document", "deliverable", "version").filter(
                    id=object_id, deliverable__right__in=request.membership.rights
                ),
            )
        ),
        None,
    )
    if not item:
        raise Http404
    withdrawn = item.version if item.version_id and item.version.status == "withdrawn" else None
    note = (
        decrypt_text(withdrawn.withdrawal_note_enc, "version-withdrawal-note", business_id, withdrawn.id)
        if withdrawn
        else ""
    )
    # The note a person wrote to let a held report through. An automatic publication keeps the system's own
    # line there, in English, which is no one's approval: it is not shown.
    review_note = (
        decrypt_text(item.review_note_enc, "submission-review-note", business_id, item.id)
        if item.review_note_enc and item.version_id and item.version.publisher_id
        else ""
    )
    return render(
        request,
        "submission.html",
        context(
            request,
            business_id,
            "publish",
            submission=item,
            withdrawal_note=note,
            review_note=review_note,
        ),
    )


@endpoint("publication_upload", methods=("POST",), office=True, files=1)
def publication_upload(request, business_id):
    from apps.publishing.services import submit

    data = input_data(request)
    if "file" not in request.FILES:
        raise DomainError("file_required")
    upload = request.FILES["file"]
    # Scripts send the publication's details as JSON, or every one of them as fields; the office's form sends three.
    metadata = (
        json_object(data["metadata"])
        if "metadata" in data
        else data
        if {"sha256", "source_ref"} <= set(data)
        else _form_metadata(request, data, upload, business_id)
    )
    item, new = submit(upload, metadata, request.user, "staff", False)
    return respond(
        request,
        {"id": str(item.id), "state": item.status},
        deep_link(business_id, f"office/publish/{item.id}/"),
        201 if new else 200,
        "Παραλήφθηκε· ελέγχεται τώρα." if new else "Αυτό το αρχείο έχει ήδη σταλεί.",
    )


@endpoint("publication_approve", methods=("POST",), office=True)
def publication_approve(request, business_id, object_id):
    from apps.publishing.services import publish

    data = input_data(request)
    version = publish(
        object_id,
        request.user,
        data.get("note", ""),
        data.get("rendered_review") in (True, "true", "1", "on"),
    )
    return respond(request, {"id": str(version.id)}, deep_link(business_id, f"numbers/{version.id}/"))


@endpoint("publication_withdraw", methods=("POST",), office=True)
def publication_withdraw(request, business_id, object_id):
    from apps.publishing.services import withdraw

    version = withdraw(object_id, request.user, input_data(request).get("note", ""))
    submission = Submission.objects.filter(version=version).values_list("id", flat=True).first()
    return respond(
        request,
        {"withdrawn": True},
        deep_link(business_id, f"office/publish/{submission}/" if submission else "office/publish/"),
        message="Η έκδοση αποσύρθηκε.",
    )


@endpoint("media_job", methods=("POST",), office=True)
def media_job(request, business_id, object_id):
    from apps.ai_jobs.services import enqueue
    from apps.documents.services import accessible_document

    data = input_data(request)
    version = Version.objects.select_related("document", "deliverable").get(id=object_id, status="published")
    membership_for(request.user, version.deliverable.right, office=True)
    # The one asking reads the report too, as the one approving: the script it sets is the version's for good.
    accessible_document(request.user, version.document_id, clean=False, purged_ok=True)
    kind = data.get("kind")
    if kind not in {"narrate", "video"}:
        raise DomainError("invalid_media_kind")
    from apps.ai_jobs.services import VOICE_TEXT_LIMIT, wanted

    wanted(kind)  # refused in words before the script is kept: a piece that is off makes nothing

    script = text(
        data.get("script", ""), VOICE_TEXT_LIMIT, "script_too_long"
    )  # the worker speaks no more (dgx/speech.py)
    if not script.strip():
        raise DomainError("approved_script_required")
    steps = walkthrough_steps(
        data.get("walkthrough", [])
    )  # refused here, not stored for the worker to refuse
    existing = decrypt_text(version.script_enc, "version-script", business_id, version.id)
    if existing and existing != script:
        raise DomainError("new_deliverable_version_required_for_changed_script", status=409)
    version.script_enc = encrypt_text(script, "version-script", business_id, version.id)
    version.script_approved_by = request.user
    version.save(update_fields=["script_enc", "script_approved_by"])
    payload = {"document_id": str(version.document_id), "approved_script": script, "walkthrough": steps}
    from core.crypto import digest

    snapshot = {
        str(version.document_id): version.document.sha256,
        "version:" + str(version.id): version.number,
        "script:" + str(version.id): digest(script.encode()),
    }
    if version.audio_id:
        payload["audio_id"] = str(version.audio_id)
        snapshot[str(version.audio_id)] = version.audio.sha256
    job = enqueue(kind, "version", version.id, payload, request.user, snapshot)
    return JsonResponse({"id": str(job.id)}, status=201)


@endpoint("media_approve", methods=("POST",), office=True)
def media_approve(request, business_id, object_id):
    from apps.ai_jobs.services import approve_media

    approve_media(object_id, request.user)
    return JsonResponse({"approved": True})
