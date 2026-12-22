"""Workflow views: documents."""

import sys
from apps.audit.services import record
from apps.businesses.models import Business
from apps.messaging.models import Message
from apps.messaging.models import Task
from apps.messaging.services import FINISHED_TASKS
from apps.messaging.services import SENT_BEFORE
from apps.publishing.models import Version
from core.errors import DomainError
from core.http import endpoint
from core.policy import OFFICE
from core.policy import check_download
from core.policy import membership_for
from core.runtime import decrypt_text
from core.validation import deep_link
from django.db.models import Q
from django.http import HttpResponse
from django.http import JsonResponse
from django.shortcuts import redirect
from django.shortcuts import render
from django.utils import timezone
import json
from ._shared import MAX_FILES_PER_SEND, _uuid_or_none, context, input_data, respond


def _bank_page():
    """Read core.views.BANK_PAGE dynamically so test monkeypatches on core.views take effect."""
    return sys.modules["core.views"].BANK_PAGE


BANK_PAGE = 200  # files on one page of the bank folder


@endpoint("documents", right="documents")
def documents(request, business_id):
    """«Ο φάκελός σας»: what the office sends, each file downloadable for 30 days and then gone
    from the server; with `?from=you`, what the client sent. The bank folder and the voice notes have pages of their
    own."""
    from apps.documents.services import visible_documents

    before = _uuid_or_none(request.GET.get("before"))
    mine = request.GET.get("from") == "you"
    visible, more = visible_documents(
        request.user,
        request.membership,
        before,
        limit=50,  # as many as «Λήψη όλων» takes
        on="sent" if mine else "folder",
    )
    files = _shelved(visible)
    return render(
        request,
        "documents.html",
        context(
            request,
            business_id,
            "documents",
            mine=mine,
            more=more,
            paged=bool(before),
            last=visible[-1].id if visible else None,
            documents=files if mine else [f for f in files if not f.purged_at],
            expired=[] if mine else [f for f in files if f.purged_at],
        ),
    )


def _shelved(docs):
    """Files as the folders show them: a deliverable by its title (a narration or a video by its report's), and until
    when the server keeps an office file (FOLDER_DAYS), in days from today."""
    from apps.documents.services import available_until, days_left, folder_title, left_label
    from apps.publishing.services import media_reports

    docs = list(docs)
    today = timezone.localdate()
    # The newest version that carries each file: a correction says so, with its history a click away.
    versions = {
        v.document_id: v
        for v in Version.objects.filter(document_id__in=[d.id for d in docs])
        .order_by("number")
        .only("id", "document_id", "number", "title")
    }
    media = media_reports(docs)
    for d in docs:
        report, version = media.get(d.id), versions.get(d.id)
        d.corrected = version if version and version.number > 1 else None
        d.title = folder_title(d, version, report)
        d.until = available_until(d)
        d.days_left = days_left(d.until, today) if d.until else None
        d.left_label = None if d.days_left is None or d.days_left > 5 else left_label(d.days_left)
    return docs


@endpoint("bank_folder", right="reports")
def bank_folder(request, business_id):
    """«Τραπεζικός φάκελος»: what the office prepares for the client's bank, apart from the monthly
    deliverables, each file for 30 days; and the client's requests for more, written or spoken, which the office
    answers by adding files here by hand."""
    from apps.documents.services import visible_documents

    # _bank_page() files a page, with «Παλαιότερα» for the rest, as «Ο φάκελός σας» pages (documents): the page stopped
    # at its first 200 and said nothing, so an older file still on the server could not be opened from it.
    before = _uuid_or_none(request.GET.get("before"))
    visible, more = visible_documents(request.user, request.membership, before, limit=_bank_page(), on="bank")
    files = _shelved(visible)
    current = [f for f in files if not f.purged_at]
    packable = [str(f.id) for f in current if f.scan_state == "clean" and f.mime != "text/html"]
    # One ZIP takes 50 files, the newest of the page shown; the button says so when there are more.
    return render(
        request,
        "bank.html",
        context(
            request,
            business_id,
            "bank",
            files=current,
            more=more,
            paged=bool(before),
            last=visible[-1].id if visible else None,
            expired=[f for f in files if f.purged_at],
            asks=_bank_requests(request),
            pack=json.dumps(packable[:50]),
            packed=min(len(packable), 50),
            capped=len(packable) > 50,
        ),
    )


def _bank_requests(request):
    """The bank folder's requests this person may read, newest first, and where each stands: sent, seen by the office,
    in hand, done."""
    from apps.messaging.services import is_visible, present_messages

    rows = [
        m
        for m in Message.objects.filter(channel="bank", direction="in")
        .select_related("document", "sender")
        .order_by("-created_at", "-id")[:200]
        if is_visible(request.membership, request.user, m)
    ][:30]
    tasks = dict(Task.objects.filter(message_id__in=[m.id for m in rows]).values_list("message_id", "status"))
    asks = list(reversed(present_messages(request.user, request.membership, rows)))
    for ask, row in zip(asks, rows):
        status = tasks.get(row.id, "new")
        ask["state"] = (
            "done"
            if status in FINISHED_TASKS
            else "working"
            if status != "new"
            else "seen"
            if row.read_by_office_at
            else "sent"
        )
    return asks


@endpoint("bank_request", methods=("POST",), right="reports", files=1)
def bank_request(request, business_id):
    """A request for the bank folder, in words or one recording. Nothing else is taken: the office reads it and adds
    the file itself, so a request never makes anything happen on its own (no AI draft, no automatic reply)."""
    from apps.documents.services import receive_file
    from apps.messaging.services import post_message

    if request.membership.role in OFFICE:
        raise DomainError(
            "bank_requests_come_from_clients",
            "Τα αιτήματα τα στέλνει ο πελάτης. Το γραφείο προσθέτει "
            "αρχεία από τις «Αναφορές», με κατηγορία «Τραπεζικός φάκελος».",
            403,
        )
    data = input_data(request)
    ref = str(data.get("client_reference", ""))[:100]
    document_id = None
    if "file" in request.FILES:
        staged = request.FILES["file"].staged
        if not staged.mime.startswith("audio/"):
            raise DomainError(
                "bank_request_words_or_voice",
                "Γράψτε ή ηχογραφήστε τι χρειάζεστε. Τα αρχεία σας στέλνονται από «Ο φάκελός σας».",
            )
        prior = (
            Message.objects.filter(sender=request.user, client_reference=ref)
            .select_related("document")
            .first()
            if ref
            else None
        )
        if prior:  # a retry after a lost answer: the recording is already here
            if not prior.document or prior.document.sha256 != staged.sha256:
                raise DomainError("message_idempotency_conflict", SENT_BEFORE, 409)
            document_id = prior.document_id
        else:
            document_id = receive_file(
                request.FILES["file"], request.user, source="client", right="reports"
            ).id
    message = post_message(
        request.user,
        data.get("body", ""),
        document_id,
        channel="bank",
        client_reference=ref,
        required_right="reports",
    )
    return respond(
        request,
        {"id": str(message.id)},
        deep_link(business_id, "documents/bank/"),
        201,
        "Το αίτημα στάλθηκε στο γραφείο. Θα δείτε εδώ το αρχείο μόλις το προσθέσει.",
    )


@endpoint("voice_notes", right="documents")
def voice_notes(request, business_id):
    """«Φωνητικά»: every recording, named by who it is from and when, with
    its text and the message it came in."""
    from apps.documents.services import visible_documents

    before = _uuid_or_none(request.GET.get("before"))
    notes, more = visible_documents(request.user, request.membership, before, limit=50, on="voice")
    return render(
        request,
        "voice.html",
        context(
            request,
            business_id,
            "voice",
            notes=_voiced(request, notes),
            more=more,
            paged=bool(before),
            last=notes[-1].id if notes else None,
        ),
    )


def _voiced(request, notes):
    from apps.ai_jobs.models import AIJob
    from apps.documents.models import Document
    from apps.messaging.services import is_visible
    from apps.publishing.services import media_reports

    notes = list(notes)
    ids = [n.id for n in notes]
    texts = dict(Document.objects.filter(id__in=ids).exclude(text_enc=b"").values_list("id", "text_enc"))
    carried = {}
    for message in Message.objects.filter(document_id__in=ids).order_by("created_at"):
        if message.document_id not in carried and is_visible(request.membership, request.user, message):
            carried[message.document_id] = message
    spoken = set(
        AIJob.objects.filter(kind="voice_reply", output_document_id__in=ids).values_list(
            "output_document_id", flat=True
        )
    )
    reports = media_reports(notes)
    for note in notes:
        message = carried.get(note.id)
        if note.id in reports:
            note.title, note.origin = f"Αφήγηση: {reports[note.id].title}", "office"
        elif note.id in spoken:
            note.title, note.origin = "Η απάντηση του γραφείου, με φωνή AI", "ai"
        elif note.source != "client":
            note.title, note.origin = "Από το γραφείο", "office"
        elif message and message.channel == "bank":
            note.title, note.origin = "Αίτημα για τον τραπεζικό φάκελο", "client"
        else:
            note.title, note.origin = (
                ("Το φωνητικό σας" if note.uploaded_by_id == request.user.pk else "Από τον πελάτη"),
                "client",
            )
        note.message = message
        note.transcript = (
            decrypt_text(bytes(texts[note.id]), "document-text", note.business_id, note.id)
            if note.id in texts
            else ""
        )
    return notes


@endpoint("document_upload", methods=("POST",), right="documents", files=MAX_FILES_PER_SEND)
def document_upload(request, business_id):
    from apps.documents.services import receive_file
    from apps.messaging.services import post_message

    if request.membership.role in OFFICE:  # the office's files go through the publication checks
        raise DomainError(
            "office_files_are_published",
            "Τα αρχεία του γραφείου δημοσιεύονται από Γραφείο, "
            "Δημοσιεύσεις, και στέλνονται σε μήνυμα μετά τους ελέγχους.",
            409,
        )
    files = request.FILES.getlist("file")
    if not files:
        raise DomainError("file_required")
    docs = []
    ref = str(input_data(request).get("client_reference", ""))[:90]
    for index, upload in enumerate(files, 1):
        key = f"{ref}:{index}" if ref else ""
        prior = (
            Message.objects.filter(sender=request.user, client_reference=key)
            .select_related("document")
            .first()
            if key
            else None
        )
        if prior:
            # A retry after a lost answer: this file is with us already. The same bytes reuse it, as
            # message_send does; anything else is a conflict.
            staged = getattr(upload, "staged", None)
            if not prior.document or (staged and staged.sha256 != prior.document.sha256):
                raise DomainError("message_idempotency_conflict", SENT_BEFORE, 409)
            docs.append(prior.document)
            continue
        doc = receive_file(upload, request.user, source="client")
        post_message(
            request.user,
            "Αποστολή αρχείου" if len(files) == 1 else f"Αποστολή αρχείου {index} από {len(files)}",
            doc.id,
            client_reference=key,
            required_right="documents",
            intake=True,
        )
        docs.append(doc)
    return respond(
        request,
        {"id": str(docs[0].id), "ids": [str(d.id) for d in docs], "state": docs[0].scan_state},
        deep_link(business_id, "documents/?from=you"),
        201,  # where what the client sent is
        ("Το αρχείο παραλήφθηκε." if len(docs) == 1 else f"Παραλήφθηκαν {len(docs)} αρχεία.")
        + " Ελέγχεται για ιούς και θα είναι διαθέσιμο σε λίγα λεπτά.",
    )


def _released_file(request, object_id, download=False):
    """Authorize, read the object with no transaction open, then pass the release gate: under the lock the
    device, access, rights, download flag and the document itself are read again before anything is returned."""
    from apps.documents.services import accessible_document
    from apps.documents.storage import read_object

    with request.tenant():
        if download:
            check_download()
        document = accessible_document(request.user, object_id)
        if download and document.mime == "text/html":
            raise DomainError("active_html_not_exportable", status=409)
    from core import capacity

    capacity.for_download(document.size)  # room for a large file, or 503 and Retry-After (core/capacity.py)
    raw = read_object(document)
    with request.tenant(lock=True):
        if download:
            check_download()
        current = accessible_document(request.user, object_id)
        if current.sha256 != document.sha256:
            raise DomainError("document_changed", status=409)
        # Scripts run only in a page a person reviewed rendered, or for office staff reviewing the office's
        # own deliverable before publication. A client's own upload never runs scripts, for anyone.
        office = membership_for(request.user, current.right).role in OFFICE
        current.scripts_allowed = current.mime == "text/html" and (
            current.scripts_approved or (office and current.source != "client")
        )
        record("document.download" if download else "document.view", document.id, request.user)
        from apps.documents.unopened import opened

        opened(request.membership, [current])  # the office's count of files nobody there opened, at once
    return current, raw


@endpoint("document_view", write=False, phased=True)
def document_view(request, business_id, object_id):
    document, raw = _released_file(request, object_id)
    response = HttpResponse(raw, content_type=document.mime)
    # Scripts run only in the reader's own frame: opened as a page of its own, a report's script could navigate
    # the tab away with the report in the address. The browser sets these headers; without them nothing runs.
    framed = (
        request.headers.get("Sec-Fetch-Dest") == "iframe"
        and request.headers.get("Sec-Fetch-Site") == "same-origin"
    )
    scripts = (
        "sandbox allow-scripts; default-src 'none'; script-src 'unsafe-inline' blob:; "
        if document.scripts_allowed and framed
        else "sandbox; default-src 'none'; script-src 'none'; "
    )
    response["Vary"] = "Sec-Fetch-Dest, Sec-Fetch-Site"
    response["Content-Security-Policy"] = (
        scripts + "style-src 'unsafe-inline'; img-src data: blob:; font-src data:; media-src data: blob:; "
        "connect-src 'none'; frame-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'self'"
    )
    # PDF viewers can execute PDF actions despite a response CSP sandbox. The app's PDF.js canvas reader fetches
    # the same bytes normally; a direct navigation must download rather than enter the browser's active PDF viewer.
    if document.mime == "application/pdf":
        from urllib.parse import quote
        from apps.documents.services import download_name

        response["Content-Disposition"] = "attachment; filename*=UTF-8''" + quote(download_name(document))
    else:
        response["Content-Disposition"] = "inline"
    return response


@endpoint("document_download", write=False, phased=True)
def document_download(request, business_id, object_id):
    from urllib.parse import quote

    document, raw = _released_file(request, object_id, download=True)
    from apps.documents.services import download_name

    response = HttpResponse(raw, content_type="application/octet-stream")
    response["Content-Disposition"] = "attachment; filename*=UTF-8''" + quote(download_name(document))
    return response


@endpoint("bank_pack", methods=("POST",), write=False, phased=True)
def bank_pack_view(request, business_id):
    # The right of the shelf's own page: reports for the bank folder, documents for the folder. Every file is checked
    # by its own right besides.
    from apps.documents.services import bank_pack_select, bank_pack_build, bank_pack_release

    data = input_data(request)
    ids = data.get("ids", [])
    if isinstance(ids, str):
        ids = json.loads(ids)
    bank = data.get("shelf") == "bank"
    right = "reports" if bank else "documents"
    with request.tenant():
        membership_for(request.user, right)
        documents = bank_pack_select(request.user, ids)
    from core import capacity

    capacity.for_pack(
        d.size for d in documents
    )  # room for a large ZIP, or 503 and Retry-After (core/capacity.py)
    archive = bank_pack_build(documents)  # storage reads and ZIP: no transaction, no lock
    with request.tenant(lock=True):
        membership_for(request.user, right)
        bank_pack_release(request.user, documents)
    from urllib.parse import quote

    response = HttpResponse(archive, content_type="application/zip")
    response["Content-Disposition"] = (
        f'attachment; filename="Techmerion-{"Bank" if bank else "Folder"}.zip"; '
        "filename*=UTF-8''" + quote("Τραπεζικός φάκελος.zip" if bank else "Ο φάκελός σας.zip")
    )
    return response


@endpoint("document_accept", methods=("POST",), office=True)
def document_accept(request, business_id, object_id):
    from apps.documents.services import accept_document

    accept_document(request.user, object_id)
    return JsonResponse({"accepted": True})


@endpoint("document_reader")
def document_reader(request, business_id, object_id):
    from apps.documents.services import accessible_document, shelf

    item = accessible_document(request.user, object_id)
    transcript = (
        decrypt_text(item.text_enc, "document-text", item.business_id, item.id)
        if item.mime.startswith("audio/") and item.text_enc
        else ""
    )
    # A report's file, its narration or its video, opened from an old notice or link: whether a later version took its
    # place.
    from apps.publishing.models import Version
    from apps.publishing.services import current_version

    of_file = Version.objects.filter(Q(document_id=item.id) | Q(audio_id=item.id) | Q(video_id=item.id))
    replaced = (
        of_file.filter(status="superseded").order_by("-number").first()
        if not of_file.filter(status="published").exists()
        else None
    )
    current, stands = (
        current_version(request.user, request.membership, replaced) if replaced else (None, False)
    )
    place = shelf(item)
    back = {
        "bank": ("documents/bank/", "Τραπεζικός φάκελος"),
        "voice": ("documents/voice/", "Φωνητικά"),
        "sent": ("documents/?from=you", "Όσα στείλατε"),
    }.get(place, ("documents/", "Ο φάκελός σας"))
    return render(
        request,
        "reader.html",
        context(
            request,
            business_id,
            place if place in ("bank", "voice") else "documents",
            document=_shelved([item])[0],
            transcript=transcript,
            back=back,
            older=replaced is not None,
            current=current,
            stands=stands,
        ),
    )


@endpoint("activity_export", office=True, owner=True, phased=True)
def activity_export(request, business_id):
    """«Εξαγωγή δραστηριότητας»: the client's activity in a period
    (?since=&until=, days; by default the last 90, at most a year) as a CSV for Excel, for the office's administrators
    only (office and owner: an administrator's membership, apps/audit/activity.py). The export is in the client's audit
    trail before a line leaves; the lines leave a part at a time, newest first, each part through the release gate
    again, so a revocation or a change of rights meanwhile stops the rest (EGRESS-01)."""
    from urllib.parse import quote, urlencode
    from django.http import StreamingHttpResponse
    from apps.audit import activity
    from core.http import wants_page

    try:
        since, until = activity.period(request.GET.get("since"), request.GET.get("until"))
    except (
        DomainError
    ) as e:  # back to the card, with why and the days chosen (the desktop app has no back button)
        if not wants_page(request):
            raise
        chosen = {k: request.GET[k] for k in ("since", "until") if activity.day(request.GET.get(k))}
        return redirect(
            f"/b/{business_id}/office/access/?" + urlencode({"activity": e.code, **chosen}) + "#activity"
        )
    with request.tenant(lock=True):
        afm = Business.objects.get(id=business_id).afm
        record(
            "activity.exported",
            request.membership.id,
            request.user,
            {"since": since.isoformat(), "until": until.isoformat()},
        )

    def parts():
        yield activity.BOM + activity.csv_rows([], header=True)  # the mark Excel needs to read UTF-8
        before = None
        while True:
            with (
                request.tenant()
            ):  # which events: the chain is only read, so the client's writes never wait on it
                events, before = activity.events(since, until, before)
            with request.tenant(lock=True):  # the part is made inside the gate, so its last check comes after
                part = activity.csv_rows(activity.lines(request.user, request.membership, events))
            yield part
            if before is None:
                break

    first, last = activity.days(since, until)
    response = StreamingHttpResponse(parts(), content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = (
        f'attachment; filename="activity-{afm}-{first}-{last}.csv"; '
        f"filename*=UTF-8''{quote(f'Δραστηριότητα {afm} {first:%d-%m-%Y} έως {last:%d-%m-%Y}.csv')}"
    )
    response["Cache-Control"] = "no-store"
    response["X-Content-Type-Options"] = "nosniff"
    return response
