"""Workflow views: messages."""

from apps.audit.services import record
from apps.businesses.models import Business
from apps.businesses.models import Membership
from apps.messaging.models import DraftReply
from apps.messaging.models import Message
from apps.messaging.models import Task
from apps.messaging.services import FINISHED_TASKS
from apps.messaging.services import SENT_BEFORE
from core.errors import DomainError
from core.http import endpoint
from core.policy import OFFICE
from core.policy import membership_for
from core.runtime import decrypt_text
from core.validation import deep_link
from django.db.models import Q
from django.http import Http404
from django.http import JsonResponse
from django.shortcuts import render
from ._shared import _uuid_or_none, _views, context, input_data, respond


@endpoint("messages", right="messages")
def messages(request, business_id):
    from apps.messaging.services import view_mark, visible_messages
    from apps.messaging.ask import ask_prefill

    before = _uuid_or_none(request.GET.get("before"))
    # The membership the request checked, with the conversation rule it read: the same rule picks the messages and
    # is checked again before they leave.
    items = visible_messages(request.user, before=before, member=request.membership)
    # A notice's message older than the newest page: the page that ends with it, if this person may read it.
    at = _uuid_or_none(request.GET.get("at"))
    paged = bool(before)
    if at and not before and not any(item["id"] == str(at) for item in items):
        older = visible_messages(request.user, through=at, member=request.membership)
        if older and older[-1]["id"] == str(at):
            items, paged = older, True
    return render(
        request,
        "messages.html",
        context(
            request,
            business_id,
            "messages",
            messages=items,
            paged=paged,
            shows=[
                path
                for item in items
                for path in (
                    f"{request.path}#message-{item['id']}",
                    f"{request.path}?at={item['id']}#message-{item['id']}",
                )
            ],
            older=bool(items and items[0].get("older")),
            view=view_mark(request.membership),
            prefill=ask_prefill(request.user, request.membership, request.GET.get("ref")),
            about=str(request.GET.get("ref") or "")[:300],
        ),
    )


@endpoint("messages_api", right="messages")
def messages_api(request, business_id):
    from apps.messaging.services import message_rows, present_messages, rows_state, view_mark, with_bodies
    from django.template.loader import render_to_string

    # What the set of messages depends on: the page compares it with the one it was drawn under, and takes off what
    # left the set. An older page has no feed and asks for this alone.
    view = view_mark(request.membership)
    if request.GET.get("peek"):
        return JsonResponse({"view": view})
    rows, more = message_rows(request.user, request.membership, bodies=False)
    # Polled every few seconds: when nothing visible changed, say so, before any message is read or decrypted.
    # The office's labels follow the conversation rule (« → όλη η επιχείρηση»): a switch changes the state,
    # and so does a change of role or rights, for everyone.
    state = rows_state(rows, view)
    if request.GET.get("state") == state:
        return JsonResponse({"state": state, "view": view, "unchanged": True})
    items = present_messages(request.user, request.membership, with_bodies(rows), more)
    page = {"business": {"id": business_id}, "is_office": request.membership.role in OFFICE}
    # The same bubble as the page, reply buttons and forms included: the page needs nothing else.
    return JsonResponse(
        {
            "state": state,
            "view": view,
            "older": more,  # false: these are all the messages this person may read
            "messages": [
                {"id": m["id"], "html": render_to_string("_bubble.html", {**page, "m": m}, request)}
                for m in items
            ],
        }
    )


@endpoint("message_send", methods=("POST",), right="messages", files=1)
def message_send(request, business_id):
    from apps.messaging.services import post_message
    from apps.documents.services import receive_file

    data = input_data(request)
    document_id = data.get("document_id") or None
    ref = str(data.get("client_reference", ""))[:100]
    prior = (
        Message.objects.filter(sender=request.user, client_reference=ref).select_related("document").first()
        if ref
        else None
    )
    if "file" in request.FILES and prior:
        # A retry after a lost answer: the file is already with us. Same bytes reuse it; anything else is a conflict.
        staged = getattr(request.FILES["file"], "staged", None)
        if not prior.document or (staged and staged.sha256 != prior.document.sha256):
            raise DomainError("message_idempotency_conflict", SENT_BEFORE, 409)
        document_id = prior.document_id
    elif "file" in request.FILES:
        right = data.get("required_right", "documents")
        if right == "messages":
            right = "documents"
        membership_for(request.user, right)
        doc = receive_file(
            request.FILES["file"],
            request.user,
            source="client" if request.membership.role not in OFFICE else "staff",
            right=right,
        )
        document_id = doc.id
    if data.get("internal") in (True, "true", "1"):
        raise DomainError("use_internal_note_endpoint", status=403)
    from apps.messaging.ask import about_rights

    restrict = about_rights(request.user, request.membership, data["about"]) if data.get("about") else ()
    message = post_message(
        request.user,
        data.get("body", ""),
        document_id,
        client_reference=data.get("client_reference", ""),
        reply_to_id=data.get("reply_to") or None,
        required_right=data.get("required_right", "messages"),
        restrict=restrict,
        about=str(data.get("about") or ""),
    )
    # An office recording waits for its scan and the office's confirmation before the client sees it: not yet "sent".
    words = (
        "Στάλθηκε στο γραφείο."
        if request.membership.role not in OFFICE
        else "Στάλθηκε στον πελάτη."
        if message.released_at
        else "Αποθηκεύτηκε. Θα σταλεί στον πελάτη μόλις ελεγχθεί και επιβεβαιώσετε την αποστολή."
    )
    return respond(
        request,
        {"id": str(message.id), "released": bool(message.released_at)},
        deep_link(business_id, "messages/"),
        201,
        words,
    )


@endpoint("message_read", methods=("POST",), right="messages", write=False, counts=False)
def message_read(request, business_id, object_id):
    from apps.messaging.services import mark_read

    mark_read(request.user, object_id)
    return JsonResponse({"read": True})


def message_path(path):
    """A message's link, with `?at=` so the page holds it however old. Notices made before that kept only the
    fragment, which never reaches the server: followed, they get it too."""
    import re

    old = re.fullmatch(r"(/b/[0-9a-f-]{36}/messages/)#message-([0-9a-f-]{36})", path or "")
    return f"{old[1]}?at={old[2]}#message-{old[2]}" if old else path


INBOX_FINISHED = 30


# Open tasks shown at once, oldest first; the next ones show as these close. Every open task was decrypted on
# each load, and a reply written in the conversation leaves its task open, so they add up.
INBOX_OPEN = 100


@endpoint("office_inbox", office=True, right="messages")
def office_inbox(request, business_id):
    from apps.messaging.services import (
        is_visible,
        shows_task,
        who,
    )  # who: drafts too, with no task

    def visible(task):
        return shows_task(request.membership, request.user, task)

    # Open work first, oldest first, then the latest finished: every task ever made was read and decrypted, oldest
    # first, with one more query per attachment. Older finished work stays in the conversation.
    # The rights are asked of the database first, so a clerk without payroll does not read every payroll task ever
    # finished on the way to thirty they may see; visible() still decides.
    rights = sorted(request.membership.rights)
    tasks = (
        Task.objects.select_related("owner", "message__document", "message__sender", "document")
        .defer("document__text_enc", "message__document__text_enc")
        .filter(
            Q(message__isnull=True) | Q(message__audience_rights__contained_by=rights),
            Q(document__isnull=True) | Q(document__right__in=rights),
            Q(message__document__isnull=True) | Q(message__document__right__in=rights),
        )
    )
    open_limit = _views().INBOX_OPEN
    chosen, waiting = [], 0
    for task in (
        tasks.exclude(status__in=FINISHED_TASKS).order_by("created_at", "id").iterator(chunk_size=100)
    ):
        if not visible(task):
            continue
        if len(chosen) < open_limit:
            chosen.append(task)
        else:
            waiting += 1  # counted, not read: the page says how many more wait
    shown = len(chosen)
    finished = 0
    for task in tasks.filter(status__in=FINISHED_TASKS).order_by("-updated_at").iterator(chunk_size=50):
        if finished == _views().INBOX_FINISHED:
            break
        if visible(task):
            chosen.append(task)
            finished += 1
    # A recording's transcript is kept once, on the recording; only the chosen tasks' recordings are read.
    from apps.documents.models import Document

    heard = dict(
        Document.objects.filter(
            id__in=[t.document_id for t in chosen if t.document_id and t.document.mime.startswith("audio/")]
        ).values_list("id", "text_enc")
    )
    rows = []
    for task in chosen:
        spoken = heard.get(task.document_id)
        rows.append(
            {
                "task": task,
                "seen": task_seen(task),
                "text": decrypt_text(task.message.body_enc, "message", business_id, task.message_id)
                if task.message_id
                else "",
                "sender": who(task.message.sender)
                if task.message_id and task.message.direction == "in"
                else "",
                "transcript": decrypt_text(bytes(spoken), "document-text", business_id, task.document_id)
                if spoken
                else "",
            }
        )
    drafts = []
    readable = {}
    from apps.documents.services import accessible_document

    def may_read(source):  # many drafts cite the same files: each is checked once per page
        if source not in readable:
            try:
                accessible_document(request.user, source)
                readable[source] = True
            except (DomainError, Http404):
                readable[source] = False
        return readable[source]

    for d in DraftReply.objects.filter(status="review").select_related("message__sender"):
        if not is_visible(request.membership, request.user, d.message):
            continue
        # A report's file is among its sources too, so the staff member's rights to the report are checked here.
        if all(may_read(s) for s in d.source_snapshot if not s.startswith(("knowledge:", "version:"))):
            # The question it answers and who asked it, as the approval sends it to them.
            asked = decrypt_text(d.message.body_enc, "message", business_id, d.message_id)
            drafts.append(
                {
                    "item": d,
                    "text": decrypt_text(d.body_enc, "draft", business_id, d.id),
                    "sender": who(d.message.sender),
                    "asked": asked[:160] + ("…" if len(asked) > 160 else ""),
                }
            )
    # Who can take a task: the office people of this client still on the firm's staff, by task_assign's own rule (a
    # departed clerk was offered and then refused); task_assign re-checks rights too.
    from core.policy import office_capability

    firm = Business.objects.get(id=business_id).firm_id
    staff = [
        m.person
        for m in Membership.objects.filter(role__in=OFFICE, active=True)
        .select_related("person")
        .order_by("person__email")
        if office_capability(m.person, firm)
    ]
    staff_ids = {person.id for person in staff}
    for row in rows:
        row["owner_missing"] = bool(row["task"].owner_id and row["task"].owner_id not in staff_ids)
    return render(
        request,
        "office_inbox.html",
        context(
            request,
            business_id,
            "inbox",
            tasks=rows,
            drafts=drafts,
            staff=staff,
            open_shown=shown,
            open_waiting=waiting,
        ),
    )


def task_seen(task):
    """What a task's form showed when the page was made: its status and its owner. The form sends it back, and one
    that no longer matches was opened before the task changed in another view (such a
    form reopened a task closed meanwhile)."""
    return f"{task.status}:{task.owner_id or ''}"


@endpoint("task_assign", methods=("POST",), office=True, right="messages")
def task_assign(request, business_id, object_id):
    data = input_data(request)
    task = Task.objects.select_for_update().get(id=object_id)
    if task.document_id:
        from apps.documents.services import accessible_document

        accessible_document(
            request.user, task.document_id, clean=False, purged_ok=True
        )  # the task needs the row only
    target = (
        Membership.objects.filter(person_id=data.get("owner"), role__in=OFFICE, active=True)
        .select_related("person")
        .first()
    )
    from core.policy import office_capability

    if target and not office_capability(target.person, Business.objects.get(id=business_id).firm_id):
        target = None
    if not target or (task.document_id and task.document.right not in target.rights):
        raise DomainError("assigned_owner_not_authorized")
    if task.message_id:
        from apps.messaging.services import require_visible, is_visible

        require_visible(request.user, task.message)
        if not is_visible(target, target.person, task.message):
            raise DomainError("assigned_owner_not_authorized")
    # The row is locked: a form that saw another status or owner, or says nothing of what it saw, changes nothing.
    # Reopening a finished task stays possible, from a page that shows it finished.
    if data.get("seen") != task_seen(task):
        raise DomainError("task_changed", "Η εργασία άλλαξε ή έκλεισε στο μεταξύ. Ανανεώστε τη σελίδα.", 409)
    # Changing only the owner keeps the status; a new task becomes assigned.
    state = data.get("status") or ("assigned" if task.status == "new" else task.status)
    if state not in {"new", "assigned", "waiting_client", "in_progress", "answered", "closed"}:
        raise DomainError("invalid_task_state")
    task.owner = target.person
    task.status = state
    task.save()
    record("task.assigned", task.id, request.user)
    if state in FINISHED_TASKS and task.message_id:  # its drafts and draft jobs end with it
        from apps.messaging.services import end_question

        end_question(task.message_id)
    # The form takes what was saved as what it has seen (static/app.js), so a second save from the same page is a
    # fresh one. The page is not loaded again: that emptied a note being written on it; the card's badge updates in
    # place.
    from core.templatetags.labels import status_label

    return JsonResponse(
        {"assigned": True, "seen": task_seen(task), "status_label": status_label(task.status)}
    )


@endpoint("internal_note", methods=("POST",), office=True, right="messages")
def internal_note_view(request, business_id, object_id):
    from apps.messaging.services import internal_note

    note = internal_note(request.user, object_id, input_data(request).get("body", ""))
    return JsonResponse({"id": str(note.id)}, status=201)


@endpoint("send_draft", methods=("POST",), office=True)
def send_draft(request, business_id, object_id):
    from apps.messaging.services import send_draft as send

    item = send(object_id, request.user, int(input_data(request).get("version", 0)))
    return respond(request, {"id": str(item.id)}, deep_link(business_id, "office/inbox/"))


@endpoint("release_voice", methods=("POST",), office=True, right="messages")
def release_voice(request, business_id, object_id):
    from apps.messaging.services import release_voice as release

    item = release(request.user, object_id)
    return JsonResponse({"id": str(item.id), "released": True})
