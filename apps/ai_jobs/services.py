import json
import secrets
from datetime import timedelta
from django.conf import settings
from django.db.models import Q
from django.http import Http404
from django.utils import timezone
from core.crypto import token_digest
from core.errors import DomainError
from core.runtime import encrypt_text, decrypt_text
from core.tenancy import current_scope
from core.policy import membership_for
from apps.businesses.models import BusinessSettings
from apps.documents.models import Document
from apps.documents.services import accessible_document
from apps.audit.services import record
from .models import AIJob, KnowledgeItem, AutoAnswerTopic

KINDS = set(settings.AI_PIECES)
PIECE_OFF = "Αυτή η λειτουργία του AI δεν είναι ενεργή σε αυτή την εγκατάσταση."
VOICE_REPLIES_PER_DAY = 40
VOICE_TEXT_LIMIT = 2500
# The client is told the audio is machine-made (EU AI Act art. 50: synthetic audio is disclosed).
VOICE_NOTICE = "Ηχητική εκδοχή του παραπάνω μηνύματος, με φωνή που παράγεται από AI."


def runs(kind):
    """Whether this installation runs an AI piece (settings.AI_KINDS). What the app queues by
    itself is not queued while its piece is off, so no sealed copy of a client's words waits for a worker that never
    takes it; what a person asks for is refused in words (wanted)."""
    return kind in settings.AI_KINDS


def wanted(kind):
    """Before a person's own act makes anything for a piece: refused in words while the piece is off."""
    if not runs(kind):
        raise DomainError("ai_piece_off", PIECE_OFF, 409)


def enqueue(kind, subject_kind, subject_id, payload, requester=None, source_snapshot=None):
    if kind not in KINDS:
        raise DomainError("invalid_ai_job_kind")
    wanted(kind)  # the last fence: nothing is sealed into a job no worker will be handed
    job = AIJob(
        kind=kind,
        subject_kind=subject_kind,
        subject_id=subject_id,
        requester=requester,
        source_snapshot=source_snapshot or {},
    )
    job.business_id = current_scope().business_id
    job.input_enc = encrypt_text(json.dumps(payload, ensure_ascii=False), "ai-input", job.business_id, job.id)
    job.save()
    record("ai.queued", job.id, requester, {"kind": kind})
    return job


def has_claimable(kinds, flags=None):
    """Lock-free read-only check before worker_claim takes the business lock: True only when an expired lease or a
    claimable queued job exists for this business."""
    if flags is None:
        if BusinessSettings.objects.filter(ai_paused=True).exists():
            return False
    elif flags.ai_paused:
        return False
    if not set(kinds) <= KINDS:
        raise DomainError("invalid_job_kinds")
    active = [kind for kind in kinds if runs(kind)]
    now = timezone.now()
    due = Q(status="leased", lease_until__lte=now)
    if active:
        due |= Q(status="queued", kind__in=active, attempts__lt=3)
    return AIJob.objects.filter(due).exists()


def claim(credential, kinds, flags=None):
    if flags is None:
        flags, _ = BusinessSettings.objects.get_or_create()
    if flags.ai_paused:
        return None
    if not set(kinds) <= KINDS:
        raise DomainError("invalid_job_kinds")
    kinds = [kind for kind in kinds if runs(kind)]  # a worker is handed only what this installation runs
    now = timezone.now()
    expired = AIJob.objects.select_for_update().filter(status="leased", lease_until__lte=now)
    for item in expired:
        item.status = "queued" if item.attempts < 3 else "failed"
        item.lease_hash = ""
        item.lease_until = None
        item.error_code = "lease_expired"
        item.save()
        if item.status == "failed":
            fail_publication_check(item)
    # Checked before anything leaves: a job waits in the queue while its sources are withdrawn or the person who asked
    # loses access, and draft jobs carry the source text itself. Stale ones are closed, not sent.
    job = None
    for candidate in (
        AIJob.objects.select_for_update(skip_locked=True)
        .filter(status="queued", kind__in=kinds, attempts__lt=3)
        .order_by("created_at")[:25]
    ):
        if still_allowed(candidate):
            job = candidate
            break
        candidate.status = "stale"
        candidate.error_code = "source_changed"
        candidate.save(update_fields=["status", "error_code", "updated_at"])
    if not job:
        return None
    lease = secrets.token_urlsafe(32)
    job.status = "leased"
    job.worker_id = str(credential.id)
    job.lease_hash = token_digest(settings.TOKEN_PEPPER, lease, "ai-lease")
    job.lease_until = now + timedelta(minutes=3)
    job.started_at = now
    job.attempts += 1
    job.save()
    payload = json.loads(decrypt_text(job.input_enc, "ai-input", job.business_id, job.id))
    return {
        "id": str(job.id),
        "kind": job.kind,
        "lease": lease,
        "input": payload,
        "source_snapshot": job.source_snapshot,
    }


def close_unserved(now=None):
    """In the sweep, under the business lock: what a piece had queued before it was switched off is closed and
    keeps no copy of what it was to read. Returns how many."""
    off = KINDS - set(settings.AI_KINDS)
    if not off:
        return 0
    return AIJob.objects.filter(status="queued", kind__in=off).update(
        status="stale", error_code="piece_off", input_enc=b"", updated_at=now or timezone.now()
    )


def leased_job(credential, job_id, lease, lock=True):
    """`lock=False` for reads (job input): checks the lease without holding the job row."""
    flags, _ = BusinessSettings.objects.get_or_create()
    if flags.ai_paused:
        raise DomainError("ai_paused", status=423)
    rows = AIJob.objects.select_for_update() if lock else AIJob.objects
    job = rows.filter(
        id=job_id,
        status="leased",
        worker_id=str(credential.id),
        lease_hash=token_digest(settings.TOKEN_PEPPER, lease, "ai-lease"),
        lease_until__gt=timezone.now(),
    ).first()
    if not job:
        raise DomainError("invalid_lease", status=409)
    return job


def heartbeat(credential, job_id, lease):
    job = leased_job(credential, job_id, lease)
    if job.started_at < timezone.now() - timedelta(minutes=30):
        raise DomainError("job_hard_timeout", status=409)
    job.lease_until = timezone.now() + timedelta(minutes=3)
    job.save(update_fields=["lease_until", "updated_at"])


def source_current(job):
    for key, expected in job.source_snapshot.items():
        if key.startswith("script:"):
            from apps.publishing.models import Version
            from core.crypto import digest

            version = Version.objects.filter(id=key.split(":", 1)[1], status="published").first()
            if (
                not version
                or digest(
                    decrypt_text(
                        version.script_enc, "version-script", version.business_id, version.id
                    ).encode()
                )
                != expected
            ):
                return False
            continue
        if key.startswith("version:"):
            from apps.publishing.models import Version

            if not Version.objects.filter(
                id=key.split(":", 1)[1], number=expected, status="published"
            ).exists():
                return False
            continue
        if key.startswith("knowledge:"):
            knowledge = KnowledgeItem.objects.filter(id=key.split(":", 1)[1], approved=True).first()
            if not knowledge or knowledge.revision != expected:
                return False
            continue
        if key.startswith("message:"):
            from apps.messaging.models import Message
            from core.crypto import digest

            message = Message.objects.filter(
                id=key.split(":", 1)[1], direction="out", released_at__isnull=False, purged_at__isnull=True
            ).first()
            if (
                not message
                or digest(decrypt_text(message.body_enc, "message", message.business_id, message.id).encode())
                != expected
            ):
                return False
            continue
        document = Document.objects.filter(
            id=key, sha256=expected, scan_state="clean", withdrawn=False, purged_at__isnull=True
        ).first()
        if not document:
            return False
        if job.requester_id:
            try:
                accessible_document(job.requester, document.id)
            except Exception:
                return False
    return True


def still_allowed(job):
    """The sources are as they were and the person who asked may still use this business, and still read the
    question itself: a draft job carries a copy of it. A draft for a question whose task the office already
    answered or closed is not wanted."""
    if job.kind == "draft_reply" and job.subject_kind == "message":
        from apps.messaging.services import question_done

        if question_done(job.subject_id):
            return False
    if job.requester_id:
        try:
            membership_for(job.requester)
            if job.kind == "draft_reply" and job.subject_kind == "message":
                from apps.messaging.models import Message
                from apps.messaging.services import require_visible

                require_visible(job.requester, Message.objects.get(id=job.subject_id))
        except Exception:
            return False
    return source_current(job)


def input_document(credential, job_id, lease, document_id):
    job = leased_job(credential, job_id, lease, lock=False)
    if str(document_id) not in job.source_snapshot:
        raise DomainError("document_outside_job", status=404)
    # The job still wanted, as for its result: a question the office finished meanwhile reads nothing.
    if not still_allowed(job):
        raise DomainError("job_source_changed", status=409)
    document = Document.objects.filter(
        id=document_id, scan_state="clean", withdrawn=False, purged_at__isnull=True
    ).first()
    if not document or document.sha256 != job.source_snapshot[str(document_id)]:
        raise DomainError("job_source_changed", status=409)
    return document


def finish(credential, job_id, lease, result, model):
    if not isinstance(result, dict) or len(json.dumps(result)) > 200000 or len(model) > 120:
        raise DomainError("invalid_ai_result")
    job = leased_job(credential, job_id, lease)
    if not still_allowed(job):
        job.status = "stale"
        job.error_code = "source_changed"
        job.save()
        return job
    if result.get("error"):
        job.status = "failed"
        job.error_code = "model_processing_failed"
    else:
        job.status = "review"
    job.model = model
    job.finished_at = timezone.now()
    job.lease_hash = ""
    job.lease_until = None
    job.save()
    if job.status == "review":
        apply_result(job, result)
    elif job.status == "failed":
        fail_publication_check(job)
    record("ai.result", job.id, metadata={"kind": job.kind, "status": job.status}, actor_kind="worker")
    return job


def fail_publication_check(job):
    """Under the business write lock: when a required publication check reaches terminal failure (explicit worker
    failure, 3rd expired lease, or model error), immediately alert the office instead of waiting 2 hours for
    dgx_pending and show the check as stopped rather than still running."""
    if job.kind != "publication_check":
        return None
    from apps.businesses.models import OfficeAlert
    from apps.businesses.services import raise_alert
    from apps.publishing.models import Submission

    if not Submission.objects.filter(id=job.subject_id, status="awaiting_ai").exists():
        return None
    if AIJob.objects.filter(
        kind="publication_check", subject_id=job.subject_id, status__in=["queued", "leased"]
    ).exists():
        return None
    existing = OfficeAlert.objects.filter(
        kind="publication_stalled", subject_id=job.subject_id, resolved_at__isnull=True
    ).first()
    if existing:
        if existing.detail != "dgx_failed":
            existing.detail = "dgx_failed"
            existing.save(update_fields=["detail", "updated_at"])
            from core.digest import refresh_after_change

            refresh_after_change()
        return existing
    alert = raise_alert("publication_stalled", "submission", job.subject_id, "dgx_failed")
    if alert:
        from core.digest import refresh_after_change

        refresh_after_change()
    return alert


def apply_result(job, result):
    """What a job's answer changes is kept where it belongs (the checks, the transcript, the draft); the answer itself
    is not stored."""
    if job.kind == "publication_check":
        from apps.publishing.services import apply_check

        apply_check(job.subject_id, result)
        job.status = "applied"
    elif job.kind == "transcribe":
        text = result.get("text")
        if not isinstance(text, str) or len(text) > 100000:
            raise DomainError("invalid_transcript")
        from apps.documents.models import Document

        if Document.objects.filter(id=job.subject_id, purged_at__isnull=False).exists():
            raise DomainError("job_source_changed", status=409)  # the relay is done with the recording
        audio = Document.objects.filter(id=job.subject_id).first()
        if audio:
            # The text alternative shown under the player (WCAG 1.2.1), for the office's own recordings too. It travels
            # in the recording's envelope, so the relay offers the recording again from now (relay_from).
            audio.text_enc = encrypt_text(text, "document-text", audio.business_id, audio.id)
            audio.relay_from = timezone.now()
            audio.save(update_fields=["text_enc", "relay_from", "updated_at"])
        job.status = "applied"
        # Transcripts never directly file, pay, approve, publish or send a reply.
    elif job.kind == "draft_reply":
        from apps.messaging.models import Message, DraftReply

        message = Message.objects.get(id=job.subject_id)
        text = result.get("text", "")
        sources = result.get("sources", [])
        if (
            not isinstance(text, str)
            or not text
            or len(text) > 30000
            or not isinstance(sources, list)
            or not set(sources) <= set(job.source_snapshot)
        ):
            raise DomainError("answer_sources_invalid")
        draft = DraftReply(
            message=message, source_snapshot=job.source_snapshot, topic=str(result.get("topic", ""))[:80]
        )
        draft.business_id = job.business_id
        draft.body_enc = encrypt_text(text, "draft", job.business_id, draft.id)
        draft.save()
        policy = AutoAnswerTopic.objects.filter(name=draft.topic, enabled=True).first()
        # Opt-in policy + source/current-right checks. This is NOT a correctness guarantee for an LLM.
        if policy and sources and result.get("requires_accountant") is False and job.requester_id:
            member = membership_for(job.requester)
            if set(policy.rights) <= set(member.rights):
                from apps.messaging.services import send_draft

                send_draft(draft.id, None, 1, automatic=True)
        job.status = "applied"
    elif job.kind == "match_update":
        from apps.updates.services import apply_match

        apply_match(job.subject_id, result)
        job.status = "applied"
    job.save(update_fields=["status", "updated_at"])


def after_document_scan(document):
    from apps.messaging.models import Task

    if document.source == "worker":
        settle_voice_reply(document)  # a spoken copy that waited for this check
    task = Task.objects.filter(document=document).first()
    # Only a recording goes to the worker, for its text. A file is not sorted by AI: a title written from what it says
    # would carry its contents into the task's title, which keys without content:read are given.
    if (
        runs("transcribe")
        and document.mime.startswith("audio/")
        and (task and document.source == "client" or document.source == "staff")
    ):
        if not AIJob.objects.filter(
            kind="transcribe", subject_id=document.id, status__in=["queued", "leased", "review", "applied"]
        ).exists():
            enqueue(
                "transcribe",
                "document",
                document.id,
                {"document_id": str(document.id), "name": document.name, "mime": document.mime},
                source_snapshot={str(document.id): document.sha256},
            )


# What one draft may read (up to 1.8M characters were decrypted for every incoming message): the office's
# approved answers first, then the newest reports, until the budget is spent.
DRAFT_SOURCE_BUDGET = 60_000
DRAFT_SOURCE_LIMIT = 15_000


def draft_for_message(message, requester):
    """A draft answer to a client's written message, for a person of the office to read and send. With draft
    answers off nothing is read for one and nothing is queued (runs)."""
    from apps.publishing.models import Version

    if not runs("draft_reply"):
        return None
    sources = []
    snapshot = {}
    room = DRAFT_SOURCE_BUDGET
    member = membership_for(requester)
    for item in KnowledgeItem.objects.filter(approved=True).order_by("-updated_at")[:30]:
        if room <= 0:
            break
        body = decrypt_text(item.body_enc, "knowledge", item.business_id, item.id)[
            : min(DRAFT_SOURCE_LIMIT, room)
        ]
        key = "knowledge:" + str(item.id)
        snapshot[key] = item.revision
        room -= len(body)
        sources.append({"id": key, "text": body})
    # Reports only for an asker who has the reports right, as publishing.readable_versions asks when the draft is
    # sent: without it a payroll report's text went to the model for someone with payroll and no reports, and the
    # draft could never be sent (draft_source_changed).
    versions = (
        Version.objects.filter(status="published", deliverable__right__in=member.rights).order_by(
            "-published_at"
        )[:30]
        if "reports" in member.rights
        else ()
    )
    for version in versions:
        if room <= 0:
            break
        # The asker's full read rule, not the report's right alone: a report they may not open is left out, rather than
        # the whole draft lost at claim; so is a delivered or withdrawn file. Its text is read here, only for the
        # reports the budget takes.
        try:
            doc = accessible_document(requester, version.document_id)
        except (Http404, DomainError):
            continue
        body = decrypt_text(doc.text_enc, "document-text", doc.business_id, doc.id)[
            : min(DRAFT_SOURCE_LIMIT, room)
        ]
        snapshot[str(doc.id)] = doc.sha256
        snapshot["version:" + str(version.id)] = version.number
        room -= len(body)
        sources.append({"id": str(doc.id), "text": body})
    text = decrypt_text(message.body_enc, "message", message.business_id, message.id)
    policies = [
        {"topic": p.name, "automatic": p.enabled, "clarifying_questions": p.clarification_questions}
        for p in AutoAnswerTopic.objects.all()
    ]
    return enqueue(
        "draft_reply",
        "message",
        message.id,
        {"question": text, "sources": sources, "office_topic_policies": policies},
        requester,
        snapshot,
    )


def voice_copy(message, text):
    """A spoken copy of an office text reply that has just gone to the client, in an AI voice marked as AI.
    Nobody approves each message. The failsafes: the business switched it on (and AI is not paused), only released
    text replies, nothing longer than about three minutes of speech, a daily cap, and the worker may speak only the
    exact released words (their digest is the job's source, checked again before the audio is attached)."""
    if not runs("voice_reply"):
        return None
    flags, _ = BusinessSettings.objects.get_or_create()
    if (
        not flags.voice_replies
        or flags.ai_paused
        or message.direction != "out"
        or not message.released_at
        or message.document_id
    ):
        return None
    # The words exactly as released: their digest must match the stored message when the job is claimed.
    if not text.strip() or len(text) > VOICE_TEXT_LIMIT:
        return None
    if (
        AIJob.objects.filter(kind="voice_reply", created_at__gte=timezone.now() - timedelta(days=1)).count()
        >= VOICE_REPLIES_PER_DAY
    ):
        record(
            "voice_reply.daily_cap", message.id, metadata={"cap": VOICE_REPLIES_PER_DAY}, actor_kind="system"
        )
        return None
    from core.crypto import digest

    return enqueue(
        "voice_reply",
        "message",
        message.id,
        {"text": text},
        None,
        {"message:" + str(message.id): digest(text.encode())},
    )


def hold_voice_reply(job, document, model):
    """The worker's audio waits for its virus check, and nothing of it shows until then. The check's end settles it."""
    if not document.mime.startswith("audio/"):
        raise DomainError("audio_required")
    job.output_document = document
    job.model = model[:120]
    job.status = "review"
    job.finished_at = timezone.now()
    job.lease_hash = ""
    job.lease_until = None
    job.save()


def settle_voice_reply(document, clean=True):
    """At the end of the virus check of a worker's audio, under the business lock. A clean spoken copy goes into the
    conversation if everything that let it be made still holds: the piece runs, the business still wants spoken
    copies and has not paused AI, the words stand as they were released, and the person they were written to can
    still open them (judged as release_voice judges a recording, F10). Otherwise it is dropped: the words stay as
    they are, nobody is told anything, and the file, shown to nobody, leaves with the relay's abandoned files."""
    job = (
        AIJob.objects.select_for_update()
        .filter(kind="voice_reply", status="review", output_document=document)
        .first()
    )
    if not job:
        return None
    from apps.messaging.models import Message
    from apps.messaging.services import LISTENER_LACKS, require_reader

    flags, _ = BusinessSettings.objects.get_or_create()
    reason = ""
    if not clean:
        reason = "audio_rejected"
    elif not runs("voice_reply") or not flags.voice_replies or flags.ai_paused:
        reason = "voice_replies_off"
    elif not source_current(job):
        reason = "source_changed"
    else:
        words = Message.objects.get(id=job.subject_id)
        try:
            require_reader(words.audience_person, words.audience_rights, LISTENER_LACKS)
        except DomainError:
            reason = "recipient_cannot_read"
    if not reason:
        return attach_voice_reply(job, document, job.model)
    job.status = "failed" if reason == "audio_rejected" else "stale"
    job.error_code = reason
    job.save(update_fields=["status", "error_code", "updated_at"])
    record("ai.result", job.id, metadata={"kind": job.kind, "status": job.status}, actor_kind="automation")
    return None


def attach_voice_reply(job, document, model):
    """The worker's audio, clean, becomes a released message right under the text it speaks (settle_voice_reply).
    No second notification: the client was already told about the text."""
    from apps.messaging.models import Message

    if not document.mime.startswith("audio/"):
        raise DomainError("audio_required")
    text_message = Message.objects.get(id=job.subject_id, direction="out")
    if text_message.purged_at:
        raise DomainError("job_source_changed", status=409)
    now = timezone.now()
    voice = Message(
        conversation=text_message.conversation,
        sender=text_message.sender,
        direction="out",
        channel="app",
        document=document,
        audience_rights=text_message.audience_rights,
        audience_person=text_message.audience_person,
        reply_to=text_message.reply_to,
        released_at=now,
        automatic=text_message.automatic,
    )
    voice.business_id = job.business_id
    voice.body_enc = encrypt_text(VOICE_NOTICE, "message", voice.business_id, voice.id)
    voice.save()
    document.published = True
    document.office_accepted = True
    document.accepted_at = now
    document.relay_from = now
    spoken = decrypt_text(text_message.body_enc, "message", text_message.business_id, text_message.id)
    document.text_enc = encrypt_text(spoken, "document-text", document.business_id, document.id)
    document.save()
    job.output_document = document
    job.model = model[:120]
    job.finished_at = now
    job.consumed_at = now
    job.status = "applied"
    job.lease_hash = ""
    job.lease_until = None
    job.save()
    record(
        "voice_reply.sent", voice.id, metadata={"job": str(job.id), "model": model[:120]}, actor_kind="worker"
    )
    return voice


def approve_media(job_id, actor):
    membership_for(actor, office=True)
    job = AIJob.objects.select_for_update().get(id=job_id)
    if (
        job.kind not in {"narrate", "video"}
        or job.status != "review"
        or not job.output_document_id
        or not source_current(job)
    ):
        raise DomainError("media_not_ready", status=409)
    document = Document.objects.get(id=job.output_document_id)
    if document.scan_state != "clean":
        raise DomainError("media_not_scanned", status=409)
    from apps.publishing.models import Version

    version = (
        Version.objects.select_for_update(of=("self",))
        .select_related("deliverable")
        .get(id=job.subject_id, status="published")
    )
    membership_for(actor, version.deliverable.right, office=True)
    # The one approving must read the report too, not only the one who asked.
    accessible_document(actor, version.document_id, clean=False, purged_ok=True)
    setattr(version, "audio" if job.kind == "narrate" else "video", document)
    version.save()
    document.published = True
    document.relay_from = timezone.now()
    document.save(update_fields=["published", "relay_from", "updated_at"])
    job.status = "applied"
    job.consumed_at = timezone.now()
    job.save()
    record("media.approved", document.id, actor)
