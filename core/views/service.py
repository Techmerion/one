"""Workflow views: service."""

from apps.audit.services import record
from apps.businesses.models import Business
from apps.publishing.models import Version
from core.errors import DomainError
from core.http import failure
from core.http import service_endpoint
from core.policy import check_download
from core.tenancy import tenant_context
from core.validation import json_object
from django.http import HttpResponse
from django.http import JsonResponse
from django.utils import timezone
from ._shared import _uuid_or_none, input_data


@service_endpoint("import_api", "publish:write", files=1)
def import_api(request, business_id):
    """A report file from the office's own automation, with its metadata. "figures" in the metadata, for a key that
    also has `numbers:write`: the period's figures the report was read from, kept with this delivery in the same
    step (numbers.came_with) and answered as `figures`: save_month's word, or
    {"error", "message"} for figures that cannot be taken, the file kept all the same."""
    from apps.numbers.services import came_with
    from apps.publishing.services import submit

    data = input_data(request)
    metadata = json_object(data.get("metadata", "{}"))
    if "file" not in request.FILES:
        raise DomainError("file_required")
    # Never among the file's words (kept sealed beside it, and compared when its key comes again): with the delivery.
    figures, no_numbers = metadata.pop("figures", None), None
    if figures is not None and "numbers:write" not in request.credential.scopes:
        # As api/figures/ refuses this key, with its line in the security log: the file still goes.
        from core.security_log import security_event

        no_numbers = DomainError(
            "figures_scope_required", "Το κλειδί δεν επιτρέπει νούμερα (numbers:write).", 403
        )
        security_event(request, "service_key_refused", "scope_not_allowed", key=request.credential.id)
    auto = "publish:auto" in request.credential.scopes
    item, new = submit(request.FILES["file"], metadata, None, "api", auto)
    answer = {}
    if figures is not None:
        answer["figures"] = came_with(item, figures, credential=request.credential, refused=no_numbers)
    return JsonResponse(
        {"id": str(item.id), "status": item.status, "created": new, **answer}, status=201 if new else 200
    )


def _touch_worker(credential):
    """Record authenticated worker contact on its ServiceCredential, throttled to once every 5 minutes."""
    from datetime import timedelta
    from apps.accounts.models import ServiceCredential

    now = timezone.now()
    if credential.last_seen_at is None or now - credential.last_seen_at >= timedelta(minutes=5):
        live = ServiceCredential.objects.filter(id=credential.id, revoked_at__isnull=True)
        if live.update(last_seen_at=now):
            credential.last_seen_at = now


@service_endpoint("worker_claim", "worker:claim", private=True, phased=True, counts=False)
def worker_claim(request, business_id):
    from apps.ai_jobs.services import claim, has_claimable, KINDS

    _touch_worker(request.credential)
    with request.tenant(lock=False) as flags:
        kinds = input_data(request).get("kinds", sorted(KINDS))
        if not has_claimable(kinds, flags=flags):
            return JsonResponse({"job": None})
    with request.tenant(lock=True) as flags:
        return JsonResponse({"job": claim(request.credential, kinds, flags=flags)})


@service_endpoint("worker_heartbeat", "worker:claim", private=True, counts=False)
def worker_heartbeat(request, business_id, object_id):
    from apps.ai_jobs.services import heartbeat

    heartbeat(request.credential, object_id, input_data(request).get("lease", ""))
    return JsonResponse({"ok": True})


@service_endpoint("worker_input", "worker:claim", methods=("GET",), private=True, phased=True)
def worker_input(request, business_id, object_id, document_id):
    """No row lock and no transaction during the storage read: a heartbeat must never wait behind it."""
    from apps.ai_jobs.services import input_document
    from apps.documents.storage import read_object

    lease = request.headers.get("X-Job-Lease", "")
    with request.tenant():
        doc = input_document(request.credential, object_id, lease, document_id)
    from core import capacity

    capacity.for_download(doc.size)  # the worker tries a 503 again, as any failed read
    raw = read_object(doc)
    # Release gate: lease, sources, document and key still current, the key on leaving too. Under the business lock, as
    # the question's end is (task_assign, send_draft): one finished meanwhile waits for it or is seen.
    with request.tenant(lock=True):
        current = input_document(request.credential, object_id, lease, document_id)
        if current.sha256 != doc.sha256:
            raise DomainError("job_source_changed", status=409)
        return HttpResponse(raw, content_type=doc.mime)


@service_endpoint("worker_result", "worker:claim", private=True)
def worker_result(request, business_id, object_id):
    from apps.ai_jobs.services import finish

    data = input_data(request)
    job = finish(
        request.credential,
        object_id,
        data.get("lease", ""),
        data.get("result", {}),
        data.get("model", "unspecified"),
    )
    return JsonResponse({"status": job.status})


@service_endpoint("worker_media", "worker:claim", private=True, files=1)
def worker_media(request, business_id, object_id):
    from apps.ai_jobs.services import leased_job, source_current
    from apps.documents.services import receive_file

    data = input_data(request)
    job = leased_job(request.credential, object_id, data.get("lease", ""))
    if (
        job.kind not in {"narrate", "video", "voice_reply"}
        or not source_current(job)
        or "file" not in request.FILES
    ):
        raise DomainError("invalid_media_job")
    if job.kind == "voice_reply":
        from apps.ai_jobs.services import hold_voice_reply

        doc = receive_file(request.FILES["file"], source="worker", right="messages")
        # Into the conversation once its virus check ends well, never before (settle_voice_reply).
        hold_voice_reply(job, doc, str(data.get("model", "unspecified")))
        return JsonResponse({"id": str(doc.id), "scan_state": doc.scan_state}, status=201)
    version = Version.objects.select_related("deliverable").get(id=job.subject_id)
    doc = receive_file(request.FILES["file"], source="worker", right=version.deliverable.right)
    if job.kind == "narrate" and not doc.mime.startswith("audio/"):
        raise DomainError("audio_required")
    if job.kind == "video" and doc.mime != "video/mp4":
        raise DomainError("video_required")
    job.output_document = doc
    job.model = str(data.get("model", "unspecified-local-media"))[:120]
    job.status = "review"
    job.finished_at = timezone.now()
    job.lease_hash = ""
    job.lease_until = None
    job.save()
    return JsonResponse({"id": str(doc.id), "scan_state": doc.scan_state}, status=201)


# -- The office archive (apps/relay/services.py, tools/office_archive.py). Its key (relay:archive, issued
# alone) reads every item of the businesses it names, so these routes answer on the private listener only, as the AI
# worker's do. Read-only mode and paused downloads stop them too. --
ARCHIVE_ACK_BYTES = 256  # {"sha256": 64 hex digits}: nothing longer is read


@service_endpoint("archive_list", "relay:archive", methods=("GET",), private=True)
def archive_list(request, business_id):
    """What the office archive still needs, oldest first, 100 at a time: {"items": [{kind, id, sha256 (of the
    envelope), size}], "more"}. ?after=<the last id> continues; a cursor that names no item of this business is
    refused, never read as "from the start"."""
    from apps.relay.services import known, waiting

    after = request.GET.get("after") or None
    if after is not None and not known(_uuid_or_none(after)):
        raise DomainError("invalid_cursor", status=400)
    items, more = waiting(after)
    return JsonResponse({"items": items, "more": more})


@service_endpoint("archive_item", "relay:archive", methods=("GET",), private=True, phased=True)
def archive_item(request, business_id, kind, object_id):
    """One item's envelope: exactly the bytes the archive stores, and acknowledges by their SHA-256
    (X-Envelope-SHA256). Under the business lock: the read is in the client's audit trail with the key that made it."""
    from apps.relay.services import envelope, item

    with request.tenant(lock=True):
        check_download()
        raw, digest = envelope(kind, item(kind, object_id))
        record("relay.fetched", object_id, None, {"kind": kind, "sha256": digest}, "service")
        response = HttpResponse(raw, content_type="application/json; charset=utf-8")
        response["X-Envelope-SHA256"] = digest
        return response


@service_endpoint("archive_bytes", "relay:archive", methods=("GET",), private=True, phased=True)
def archive_bytes(request, business_id, object_id):
    """A file's own bytes, decrypted: the archive must open them without this server or its keys, and the envelope it
    acknowledges names their SHA-256 and size. Read with no transaction open, then released under the lock with the
    file and the key read again. A web page too: the archive stores it and never renders it (FILE-06 is the app's)."""
    from apps.documents.storage import read_object
    from apps.relay.services import item

    with request.tenant():
        check_download()
        document = item("file", object_id)
    from core import capacity

    capacity.for_download(
        document.size
    )  # as any large download: room for it, or 503 and Retry-After (the tool waits and tries again)
    raw = read_object(document)
    with request.tenant(lock=True):
        check_download()
        current = item("file", object_id)
        if current.sha256 != document.sha256:
            raise DomainError("document_changed", status=409)
        record(
            "relay.fetched",
            current.id,
            None,
            {"kind": "file", "bytes": True, "sha256": current.sha256},
            "service",
        )
        response = HttpResponse(raw, content_type="application/octet-stream")
        response["Content-Disposition"] = "attachment"
        response["X-Content-Type-Options"] = "nosniff"
        response["X-Techmerion-Sha256"] = current.sha256
        return response


@service_endpoint("archive_ack", "relay:archive", private=True, counts=False)
def archive_ack(request, business_id, kind, object_id):
    """The archive holds this item: {"sha256": the SHA-256 of the envelope it stored}. Only the current envelope's
    counts: 409 when it changed meanwhile, 410 once the item has left. A fetch alone never counts."""
    from apps.relay.services import acknowledge

    if (
        int(request.META.get("CONTENT_LENGTH") or 0) > ARCHIVE_ACK_BYTES
        or len(request.body) > ARCHIVE_ACK_BYTES
    ):
        raise DomainError("request_too_large", status=413)
    acknowledge(kind, object_id, input_data(request).get("sha256", ""))
    return JsonResponse({"archived": True})


@service_endpoint("obligations_api", "obligations:write")
def obligations_api(request, business_id):
    """A deadline or payment from the office's own scripts,
    as the form takes it plus `key`, the script's own name for it: sent again, the first one is answered. A date
    already past is refused, as on the form."""
    from apps.obligations.services import create_obligation

    data = input_data(request)
    raw_key = str(data.get("key") or "").strip()
    if not raw_key:
        raise DomainError("key_required", "Δώστε ένα κλειδί (key) για κάθε προθεσμία.")
    if raw_key.startswith("form:"):
        raise DomainError("key_reserved", "Το κλειδί δεν μπορεί να αρχίζει με «form:».", 400)
    item, new = create_obligation(data, key=raw_key, credential=request.credential, future_only=True)
    return JsonResponse({"id": str(item.id), "created": new}, status=201 if new else 200)


@service_endpoint("figures_api", "numbers:write")
def figures_api(request, business_id):
    """Monthly totals from the office's own systems: {"months": [{"month": "2026-09", "income": "1234.56", "expenses":
    "789.00", "as_of": "2026-09-30"}, ...]}. A month the office entered or marked final is left as it is and answered
    "kept"; the same figures again are answered "unchanged"; figures as of an earlier day than those kept are answered
    "older" and not saved."""
    from apps.numbers.services import save_month

    months = input_data(request).get("months")
    if (
        not isinstance(months, list)
        or not 1 <= len(months) <= 36
        or not all(isinstance(m, dict) for m in months)
    ):
        raise DomainError("invalid_months", "Από 1 έως 36 μήνες σε κάθε αποστολή.")
    seen_periods = set()
    for month in months:
        period_key = str(month.get("quarter") or month.get("month") or "").strip()
        if period_key:
            if period_key in seen_periods:
                raise DomainError(
                    "duplicate_period",
                    f"Η περίοδος {period_key} υπάρχει πάνω από μία φορά στην ίδια αποστολή.",
                    400,
                )
            seen_periods.add(period_key)
    results = []
    for month in months:
        item, outcome = save_month(month, source="mydata", credential=request.credential)
        results.append({"month": item.month, "status": outcome, "final": item.final})
    return JsonResponse({"months": results})


def worker_businesses(request):
    """The DGX worker's list of businesses to poll: the ids on its own credential that are still active.
    Replaces a BUSINESS_IDS_JSON copy on the DGX, so revoking or deactivating takes effect without touching it."""
    from core.http import service_credential

    if request.method != "GET":
        return JsonResponse({"error": "method_not_allowed"}, status=405)
    try:
        credential = service_credential(request, "worker:claim", private=True)
    except DomainError as e:
        return failure(e)
    _touch_worker(credential)
    ids = []
    for bid in credential.business_ids:
        with tenant_context(bid):
            if Business.objects.filter(id=bid, active=True).exists():
                ids.append(str(bid))
    return JsonResponse({"businesses": ids})


@service_endpoint("worker_fail", "worker:claim", private=True)
def worker_fail(request, business_id, object_id):
    from datetime import timedelta
    from apps.ai_jobs.services import fail_publication_check, leased_job

    data = input_data(request)
    job = leased_job(request.credential, object_id, data.get("lease", ""))
    # Tried again as a lapsed lease is, a minute later and three attempts in all: a short outage of the network or of
    # a model ended the work for good. The lease itself is spent either way.
    final = job.attempts >= 3
    job.status = "failed" if final else "leased"
    job.error_code = "worker_processing_failed"
    job.lease_hash = ""
    job.lease_until = None if final else timezone.now() + timedelta(minutes=1)
    job.finished_at = timezone.now() if final else None
    job.save()
    if final:
        fail_publication_check(job)
    record(
        "ai.failed",
        job.id,
        metadata={"kind": job.kind, "attempt": job.attempts, "final": final},
        actor_kind="worker",
    )
    return JsonResponse({"status": "failed" if final else "retrying"})
