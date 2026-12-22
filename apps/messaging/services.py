import hashlib
import hmac
import json
from django.utils import timezone
from core.runtime import encrypt_text, decrypt_text
from core.policy import membership_for, OFFICE
from core.errors import DomainError
from core.tenancy import current_scope
from core.validation import deep_link, text
from apps.documents.services import accessible_document
from apps.audit.services import record
from apps.notifications.services import notify, notify_office
from .models import Conversation, Message, InternalNote, Task, DraftReply


FINISHED_TASKS = {"answered", "closed"}


def question_done(message_id):
    """Whether the office answered or closed the task of this question. The task decides: its drafts and draft jobs
    end with it, and a draft sent finishes it."""
    return Task.objects.filter(message_id=message_id, status__in=FINISHED_TASKS).exists()


def end_question(message_id):
    """A task answered or closed ends what was still being prepared for its question, for good: the drafts waiting for
    review, and the draft jobs queued or being written, their leases with them. An old form that reopens the task then
    revives none of them."""
    from apps.ai_jobs.models import AIJob

    DraftReply.objects.filter(message_id=message_id, status="review").update(status="stale")
    AIJob.objects.filter(
        kind="draft_reply", subject_kind="message", subject_id=message_id, status__in=("queued", "leased")
    ).update(
        status="stale",
        error_code="source_changed",
        lease_hash="",
        lease_until=None,
        updated_at=timezone.now(),
    )


# The same code, other words or files: the first sending may have arrived with its answer lost (a reload shows it).
SENT_BEFORE = (
    "Η προηγούμενη αποστολή από αυτή τη σελίδα ίσως έφτασε ήδη. Ανανεώστε τη σελίδα για να δείτε τι "
    "στάλθηκε και στείλτε ξανά ό,τι λείπει."
)


# A reply the person it is addressed to could not open (require_reader). Each says what to do instead.
NO_READER = (
    "Δεν στάλθηκε: ο παραλήπτης αυτής της απάντησης δεν έχει πια πρόσβαση σε αυτή την επιχείρηση. Στείλτε το ως νέο "
    "μήνυμα προς την επιχείρηση: ανοίξτε ξανά τα «Μηνύματα» και γράψτε το χωρίς «Απάντηση σε αυτό το μήνυμα»."
)
READER_LACKS = (
    "Δεν στάλθηκε: ο παραλήπτης αυτής της απάντησης δεν βλέπει «{rights}» και δεν θα μπορούσε να την ανοίξει. "
    "Απαντήστε του χωρίς αυτόν τον περιορισμό ή το συνημμένο, ή στείλτε το ως νέο μήνυμα προς την επιχείρηση "
    "(ανοίξτε ξανά τα «Μηνύματα», χωρίς «Απάντηση σε αυτό το μήνυμα»). Την πρόσβασή του την αλλάζει ο ιδιοκτήτης "
    "ή ο διαχειριστής του γραφείου από «Άνθρωποι & συσκευές»."
)
LISTENER_LACKS = (
    "Δεν στάλθηκε: ο παραλήπτης δεν βλέπει πια «{rights}» και δεν θα μπορούσε να ακούσει την ηχογράφηση. Μένει σε "
    "αναμονή: επιβεβαιώστε την αποστολή όταν αλλάξει η πρόσβασή του από «Άνθρωποι & συσκευές», ή απαντήστε του με "
    "κείμενο."
)


def require_reader(recipient, rights, lacks=READER_LACKS):
    """A reply addressed to one of the client's people must be one that person can open once it is released (neither
    the helper nor anyone else could see it, and nobody was told). Judged by the person's rights as they are now,
    against everything the reply keeps (`rights`: its restriction, its question's, its file's) and the messages right
    itself; a recording still waiting for its release is judged as released. Refused with what is missing and what to
    do instead: the audience is never widened to fit. A message to the whole business names no person, and one
    addressed to a member of the office is the office's own."""
    if recipient is None:
        return
    from apps.businesses.models import Membership
    from core.templatetags.labels import rights_label

    member = Membership.objects.filter(person=recipient, active=True, person__is_active=True).first()
    if member and member.role in OFFICE:
        return
    if not member:
        raise DomainError("recipient_cannot_read", NO_READER, 409)
    missing = {"messages", *rights} - set(member.rights)
    if missing:
        raise DomainError("recipient_cannot_read", lacks.format(rights=rights_label(sorted(missing))), 409)


def post_message(
    actor,
    body="",
    document_id=None,
    channel="app",
    client_reference="",
    reply_to_id=None,
    required_right="messages",
    intake=False,
    restrict=(),
    about="",
    notice="",
):
    # A file sent from Documents (`intake`) needs the documents right, not the messages one: a helper may hold only
    # documents. Its message is as private as the file, with no "messages" restriction of its own.
    # A request for the bank folder needs the reports right, as the folder does. The office
    # answers it by adding the file there, by hand: no AI draft and no automatic reply, so nothing in it can steer one.
    bank = channel == "bank"
    member = membership_for(actor, "reports" if bank else "documents" if intake else "messages")
    if bank and member.role in OFFICE:
        raise DomainError("bank_requests_come_from_clients", status=403)
    body = text(body, 30000, "message_empty_or_too_long")
    if not (body.strip() or document_id):
        raise DomainError("message_empty_or_too_long", "Γράψτε το μήνυμα ή επισυνάψτε ένα αρχείο.")
    # The tombstone is enough to recognise a retry; a new message cannot attach a file the relay already delivered.
    document = accessible_document(actor, document_id, clean=False, purged_ok=True) if document_id else None
    if document and document.right not in member.rights:
        raise DomainError("document_not_authorized", status=404)
    # A client's person attaches only a file they sent: carried by a private message, someone else's file (a report
    # the office published) would be closed to everyone who cannot read that message.
    if document and member.role not in OFFICE and document.uploaded_by_id != actor.pk:
        raise DomainError("document_not_authorized", status=404)
    if (
        document
        and member.role in OFFICE
        and not document.mime.startswith("audio/")
        and (not document.published or document.scan_state != "clean")
    ):
        raise DomainError(
            "publish_attachment_before_sending",
            "Δημοσιεύστε και ελέγξτε το συνημμένο πριν την αποστολή.",
            409,
        )
    if not isinstance(client_reference, str) or len(client_reference) > 100:
        raise DomainError("invalid_client_reference")
    if (
        required_right not in {"messages", "reports", "documents", "payroll"}
        or required_right not in member.rights
    ):
        raise DomainError("message_audience_right_invalid", status=403)
    if not set(restrict) <= set(member.rights):  # what the message is about keeps its restrictions
        raise DomainError("message_audience_right_invalid", status=403)
    audience = {required_right} if intake or bank else {"messages", required_right}
    audience.update(restrict)
    if document:  # with what the messages that carried it keep
        from apps.messaging.ask import carried_rights

        audience |= carried_rights(actor, member, document)
    reply_to = None
    recipient = actor if member.role not in OFFICE else None
    if reply_to_id:
        reply_to = Message.objects.get(id=reply_to_id)
        require_visible(actor, reply_to)
        recipient = reply_to.audience_person or reply_to.sender
        audience.update(reply_to.audience_rights)
    conversation, _ = Conversation.objects.get_or_create()
    # One business conversation serializes idempotency checks, without locking other clients.
    conversation = Conversation.objects.select_for_update().get(id=conversation.id)
    asked = request_digest(body, document_id, channel, reply_to_id, required_right, about)
    if client_reference:
        prior = Message.objects.filter(sender=actor, client_reference=client_reference).first()
        if prior:
            require_visible(actor, prior)
            if not hmac.compare_digest(prior.request_digest, asked):
                raise DomainError("message_idempotency_conflict", SENT_BEFORE, 409)
            return prior
    if document and document.purged_at:
        from apps.relay.services import gone

        raise gone()
    if member.role in OFFICE:
        # After the retry check: a reply that arrived is not judged again by rights that changed since.
        require_reader(recipient, audience)
    message = Message(
        conversation=conversation,
        sender=actor,
        document=document,
        channel=channel,
        direction="out" if member.role in OFFICE else "in",
        client_reference=client_reference[:100],
        audience_rights=sorted(audience),
        audience_person=recipient,
        reply_to=reply_to,
        request_digest=asked,
    )
    message.business_id = current_scope().business_id
    message.body_enc = encrypt_text(body, "message", message.business_id, message.id)
    if message.direction == "out" and (not document or document.published):
        message.released_at = timezone.now()
    message.save()
    if message.direction == "in":
        title = (
            ("Φωνητικό αίτημα για τον τραπεζικό φάκελο" if document else "Αίτημα για τον τραπεζικό φάκελο")
            if bank
            else "Αρχείο ή φωνητικό από τον πελάτη"
            if document
            else "Μήνυμα πελάτη"
        )
        task = Task.objects.create(message=message, document=document, title=title)
        notify_office(
            f"message:{message.id}",
            "Ο πελάτης ζητά αρχείο για τον τραπεζικό φάκελο: ανεβάστε το από «Νέα "
            "αναφορά», κατηγορία «Τραπεζικός φάκελος»."
            if bank
            else "Διαβάστε και αναλάβετε το νέο μήνυμα του πελάτη.",
            deep_link(message.business_id, "office/inbox/"),
            lambda member: "messages" in member.rights and shows_task(member, member.person, task),
        )
        if document:
            from apps.ai_jobs.services import after_document_scan

            if document.scan_state == "clean":
                after_document_scan(document)
        elif not bank:
            from apps.ai_jobs.services import draft_for_message

            draft_for_message(message, actor)
    elif message.released_at:
        notify_reply(
            message, notice or "Διαβάστε την απάντηση του γραφείου και στείλτε όσα στοιχεία σας ζητούνται."
        )
        if not document:
            from apps.ai_jobs.services import voice_copy

            voice_copy(message, body)
    if message.direction == "out" and not message.released_at:
        Task.objects.create(
            message=message, document=document, title="Έλεγχος και αποστολή ηχογράφησης γραφείου"
        )
    record("message.created", message.id, actor, {"direction": message.direction, "channel": channel})
    return message


def request_digest(text, document_id, channel, reply_to_id, right, about=""):
    """The request as sent, to recognise its retry; not the audience it leads to, which a later message carrying the
    same file widens: the identical retry of a lost answer was refused as a conflict."""
    asked = {
        "text": text,
        "document": str(document_id or ""),
        "channel": channel,
        "reply_to": str(reply_to_id or ""),
        "right": right,
        "about": about,
    }
    return hashlib.sha256(json.dumps(asked, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def internal_note(actor, message_id, body):
    membership_for(actor, "messages", office=True)
    body = text(body, 30000, "note_too_long")  # kept whole or refused: it was cut at 30,000 characters
    if not body.strip():
        raise DomainError("note_required", "Γράψτε τη σημείωση.")
    message = Message.objects.get(id=message_id)
    require_visible(actor, message)
    if message.document_id:
        accessible_document(actor, message.document_id, clean=False, purged_ok=True)
    note = InternalNote(message=message, author=actor)
    note.business_id = current_scope().business_id
    note.body_enc = encrypt_text(body, "internal-note", note.business_id, note.id)
    note.save()
    record("internal_note.created", note.id, actor)
    return note


def send_draft(draft_id, actor, expected_version, automatic=False):
    if actor:
        membership_for(actor, office=True)
    draft = (
        DraftReply.objects.select_for_update(of=("self",)).select_related("message__sender").get(id=draft_id)
    )
    # A draft whose question was answered or closed is ended for good (end_question), also when an old form reopened
    # the task since: the office reads why and what to do, not the general sentence.
    if draft.status == "stale" or question_done(draft.message_id):
        raise DomainError(
            "draft_question_done",
            "Η ερώτηση αυτή έχει ήδη απαντηθεί ή κλείσει και το προσχέδιο δεν στέλνεται πια. Ανανεώστε τη σελίδα· "
            "αν χρειάζεται, απαντήστε στη συνομιλία.",
            409,
        )
    if draft.version != expected_version or draft.status != "review":
        raise DomainError(
            "draft_conflict", "Το προσχέδιο άλλαξε ή στάλθηκε στο μεταξύ. Ανανεώστε τη σελίδα.", 409
        )
    # Re-check rights of the client who asked, not merely the approving member of staff.
    requester = draft.message.sender
    if not requester or not requester.is_active:
        raise DomainError("requester_unavailable", status=409)
    if actor:
        # Said in words to the member of staff, where «Δεν βρέθηκε.» was all the page showed: whoever asked can no
        # longer read the question, so not its answer either. The draft stays as it is.
        require_reader(requester, draft.message.audience_rights)
    asker = require_visible(requester, draft.message)  # the asker may still read their own question
    for key, version in draft.source_snapshot.items():
        if key.startswith("version:"):
            from apps.publishing.models import Version

            if not Version.objects.filter(
                id=key.split(":", 1)[1], number=version, status="published"
            ).exists():
                raise DomainError("draft_source_changed", status=409)
            continue
        if key.startswith("knowledge:"):
            from apps.ai_jobs.models import KnowledgeItem

            if not KnowledgeItem.objects.filter(
                id=key.split(":", 1)[1], revision=version, approved=True
            ).exists():
                raise DomainError("draft_source_changed", status=409)
        else:
            if actor:
                accessible_document(actor, key, purged_ok=True)
            doc = accessible_document(requester, key, purged_ok=True)
            if doc.purged_at or doc.sha256 != version or not doc.published:
                raise DomainError("draft_source_changed", status=409)
    # An answer is at least as restricted as the question it answers: a payroll question repeated in an automatic
    # reply stayed hidden from a messages-only helper only when the office answered by hand. And as restricted
    # as every file and report it draws on, with what they keep from the messages that carried them.
    from apps.messaging.ask import carried_rights
    from apps.publishing.services import readable_versions

    protected = {"messages", *draft.message.audience_rights}
    for key in draft.source_snapshot:
        if key.startswith("version:"):
            from apps.publishing.models import Version

            version = Version.objects.select_related("deliverable", "document").get(id=key.split(":", 1)[1])
            if not readable_versions(requester, asker, [version]):
                raise DomainError("draft_source_changed", status=409)
            protected |= {"reports", version.deliverable.right} | carried_rights(
                requester, asker, version.document
            )
        elif not key.startswith("knowledge:"):
            protected |= carried_rights(requester, asker, accessible_document(requester, key, purged_ok=True))
    text = decrypt_text(draft.body_enc, "draft", draft.business_id, draft.id)
    if automatic:
        from apps.ai_jobs.models import AutoAnswerTopic

        if not AutoAnswerTopic.objects.filter(name=draft.topic, enabled=True).exists():
            raise DomainError("automatic_topic_disabled", status=409)
        require_reader(requester, protected)  # as every reply to a named person; the draft stays for review
        message = Message(
            conversation=draft.message.conversation,
            direction="out",
            channel="app",
            released_at=timezone.now(),
            audience_rights=sorted(protected),
            audience_person=requester,
            reply_to=draft.message,
            automatic=True,
        )
        message.business_id = draft.business_id
        message.body_enc = encrypt_text(text, "message", message.business_id, message.id)
        message.save()
        notify_reply(message, "Διαβάστε την απάντηση στον χώρο επικοινωνίας σας.")
        from apps.ai_jobs.services import voice_copy

        voice_copy(message, text)
    else:
        # The audience is complete before anyone is told.
        message = post_message(actor, text, reply_to_id=draft.message_id, restrict=sorted(protected))
    draft.status = "sent"
    draft.save()
    # Finished now: the office's list of recent work is by this time.
    Task.objects.filter(message_id=draft.message_id).exclude(status__in=FINISHED_TASKS).update(
        status="answered", updated_at=timezone.now()
    )
    end_question(draft.message_id)
    record("draft.sent", draft.id, actor, {"automatic": automatic})
    return message


PAGE = 60


def who(person):
    """A client's person as the office names them: the name, or the email when none was given."""
    return (person.get_full_name() or "").strip() or person.email if person else "Πελάτης"


def _author(message, user, member):
    if message.direction == "out":
        if message.automatic:
            label = "Αυτόματη απάντηση από AI"
        elif (
            message.sender and message.sender.agent
        ):  # sent by the office's automations or agent, through a key
            label = "Βοηθός γραφείου" if member.role in OFFICE else "Το γραφείο · αυτόματο μήνυμα"
        else:
            label = "Το γραφείο"
        if (
            member.role in OFFICE
        ):  # whom it answered: the person, or everyone when conversations are kept apart
            if message.audience_person_id:
                label += " → " + who(message.audience_person)
            elif separate(member):
                label += " → όλη η επιχείρηση"
        return label
    if message.sender_id == user.pk:
        return "Εσείς"
    if member.role in OFFICE:
        return who(message.sender)
    name = (message.sender.get_full_name() if message.sender else "").strip()
    return name or "Άλλο μέλος της επιχείρησης"


def message_rows(user, member, before=None, limit=PAGE, through=None, bodies=True):
    """The newest messages this person may read, newest first, and whether older ones exist. The audience is applied
    in the query before the limit, so a business
    with many payroll messages still shows a helper a full page, and each row is checked again below. `before` pages
    by message id: by time, and by id within one instant (two messages saved at once, one was skipped). `through`: the
    page that ends with that message, for a notice of one older than the newest page. Without `bodies`
    the sealed words stay in the database: the poll of an open conversation compares the rows first (rows_state) and
    reads the words only when something changed."""
    from django.db.models import Q

    query = (
        Message.objects.select_related("document", "sender", "audience_person")
        .defer(*(("document__text_enc",) if bodies else ("document__text_enc", "body_enc")))
        .filter(
            Q(document__isnull=True) | Q(document__right__in=member.rights),
            audience_rights__contained_by=member.rights,
        )
    )
    if member.role not in OFFICE:
        query = query.filter(Q(direction="in") | Q(released_at__isnull=False))
        if member.role not in {"owner", "representative"}:
            query = query.filter(Q(audience_person=user) | Q(sender=user))
        elif separate(member):
            query = query.filter(
                Q(audience_person=user)
                | Q(sender=user)
                | Q(direction="out", audience_person__isnull=True)
                | ~Q(audience_rights__contains=["messages"])
            )
    mark = Message.objects.filter(id=before).values_list("created_at", flat=True).first() if before else None
    if mark:
        query = query.filter(Q(created_at__lt=mark) | Q(created_at=mark, id__lt=before))
    upto = (
        Message.objects.filter(id=through).values_list("created_at", flat=True).first()
        if through and not mark
        else None
    )
    if upto:
        query = query.filter(Q(created_at__lt=upto) | Q(created_at=upto, id__lte=through))
    picked = []
    more = False
    for message in query.order_by("-created_at", "-id").iterator(chunk_size=200):
        if not is_visible(member, user, message):
            continue
        if message.document_id and message.document.right not in member.rights:
            continue  # Never leak protected attachment names or associated message text.
        if len(picked) == limit:
            more = True
            break
        picked.append(message)
    return picked, more


def with_bodies(rows):
    """The sealed words of rows read without them (message_rows(bodies=False)), in one query."""
    sealed = dict(Message.objects.filter(id__in=[m.id for m in rows]).values_list("id", "body_enc"))
    for message in rows:
        message.body_enc = sealed.get(message.id, b"")
    return rows


def _read(message):
    return bool(message.read_by_client_at if message.direction == "out" else message.read_by_office_at)


def rows_state(rows, mode=None):
    """What a poller compares: which messages, waiting for release or read, and where each file's scan stands, and
    `mode`, what else the labels depend on. Nothing is decrypted."""
    # Also whether the words were cleared, and a scan that stopped for good: an open conversation kept
    # showing what had left the server, and a file that will never be checked as being checked.
    marks = [
        [
            str(m.id),
            m.direction == "out" and m.released_at is None,
            _read(m),
            bool(m.purged_at),
            (m.document.scan_state + ":" + m.document.scan_detail) if m.document_id else "",
        ]
        for m in reversed(rows)
    ]
    return hashlib.sha256(json.dumps([mode, marks] if mode is not None else marks).encode()).hexdigest()[:32]


def view_mark(member):
    """What this person's set of messages depends on besides the messages themselves: their role, their rights and the
    conversation rule. An open conversation compares it: when it changes, messages already on the page may have left
    the set, older ones than the feed returns too. Nothing is decrypted."""
    basis = [member.role, sorted(member.rights), separate(member)]
    return hashlib.sha256(json.dumps(basis).encode()).hexdigest()[:16]


def present_messages(user, member, rows, more=False):
    """The rows as the page shows them, oldest first."""
    from core.templatetags.labels import channel_label, local_time, scan_words
    from apps.documents.services import display_name

    result = []
    for message in reversed(rows):
        result.append(
            {
                "id": str(message.id),
                "expired": bool(message.purged_at),
                "body": ""
                if message.purged_at
                else decrypt_text(message.body_enc, "message", message.business_id, message.id),
                "direction": message.direction,
                "channel": message.channel,
                "channel_label": channel_label(message.channel),
                "author": _author(message, user, member),
                "automatic": message.automatic,
                "pending_release": message.direction == "out" and message.released_at is None,
                "created_at": message.created_at.isoformat(),
                "time": local_time(message.created_at),
                "document_id": str(message.document_id) if message.document_id else None,
                "document_name": display_name(message.document) if message.document else None,
                "document_mime": message.document.mime if message.document else None,
                "document_state": message.document.scan_state if message.document else None,
                "document_words": scan_words(
                    message.document, "office" if member.role in ("staff", "admin") else "client"
                )
                if message.document and message.document.scan_state != "clean"
                else None,
                "read": _read(message),
            }
        )
    if result:
        result[0]["older"] = more
    return result


def visible_messages(user, before=None, limit=PAGE, through=None, member=None):
    member = member or membership_for(user, "messages")
    return present_messages(user, member, *message_rows(user, member, before, limit, through))


def mark_read(user, message_id):
    member = membership_for(user, "messages")
    message = Message.objects.get(id=message_id)
    require_visible(user, message)
    if message.document_id:
        accessible_document(user, message.document_id, clean=False, purged_ok=True)
    field = "read_by_office_at" if member.role in OFFICE else "read_by_client_at"
    if not getattr(message, field):
        setattr(message, field, timezone.now())
        message.save(update_fields=[field, "updated_at"])
    return message


def release_voice(actor, message_id):
    membership_for(actor, "messages", office=True)
    message = (
        Message.objects.select_for_update(of=("self",))
        .select_related("document")
        .get(id=message_id, direction="out")
    )
    require_visible(actor, message)
    if message.released_at or not message.document_id or not message.document.mime.startswith("audio/"):
        raise DomainError("voice_reply_not_pending", status=409)
    # Again at its release: the person's rights may have changed while it waited for its check.
    require_reader(message.audience_person, message.audience_rights, LISTENER_LACKS)
    document = accessible_document(actor, message.document_id)
    # Explicit human confirmation of this business's audio, not automatic action from transcription.
    document.published = True
    document.office_accepted = True
    document.accepted_by = actor
    document.accepted_at = timezone.now()
    document.relay_from = timezone.now()
    document.save()  # its 30 days on the server start now
    message.released_at = timezone.now()
    message.save(update_fields=["released_at", "updated_at"])
    Task.objects.filter(message=message).update(status="answered", updated_at=timezone.now())
    notify_reply(message, "Ακούστε την ηχητική απάντηση του γραφείου.")
    record("voice_reply.released", message.id, actor)
    return message


def separate(member):
    """Whether this business keeps its owners' and representatives' conversations apart, read once
    per membership object: a page reads it once, however many messages it checks."""
    if not hasattr(member, "_separate"):
        from apps.businesses.models import BusinessSettings

        member._separate = BusinessSettings.objects.filter(separate_conversations=True).exists()
    return member._separate


def is_visible(member, user, message):
    if not set(message.audience_rights) <= set(member.rights):
        return False
    if member.role in OFFICE:
        return True
    if message.direction == "out" and not message.released_at:
        return False
    if member.role in {"owner", "representative"}:
        # Shared: the whole conversation. Separate: their own, and the office's messages to the whole business. Only
        # the conversation is kept apart: a file put in the folder from «Έγγραφα» or a bank folder request (no
        # "messages" in its audience) stays the business's, as in shared mode.
        if (
            not separate(member)
            or "messages" not in message.audience_rights
            or (message.direction == "out" and message.audience_person_id is None)
        ):
            return True
    return message.audience_person_id == user.pk or message.sender_id == user.pk


def shows_task(member, user, task):
    """Whether the office inbox shows this task to this member of staff: its message as they may read it and its file
    by the file's right. The notice of a new one reaches them alone."""
    if task.message_id and not is_visible(member, user, task.message):
        return False
    if task.document_id and task.document.right not in member.rights:
        return False
    return not (
        task.message_id and task.message.document_id and task.message.document.right not in member.rights
    )


def notify_reply(message, action_text):
    """A released reply is announced to everyone on the client's side who may read it, and to no one else: owners and
    representatives with its rights, and the helper or employee it answers."""
    from apps.businesses.models import Membership

    # The page that holds it, however many came after.
    path = deep_link(message.business_id, f"messages/?at={message.id}#message-{message.id}")
    for member in (
        Membership.objects.filter(active=True, person__is_active=True)
        .exclude(role__in=OFFICE)
        .select_related("person")
    ):
        if "messages" in member.rights and is_visible(member, member.person, message):
            notify(member.person, f"reply:{message.id}", action_text, path)


def require_visible(user, message):
    member = membership_for(user, "messages")
    if not is_visible(member, user, message):
        raise DomainError("not_found", status=404)
    return member
