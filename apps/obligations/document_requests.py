"""Documents the office asks a client for («Τι χρειάζεται το γραφείο»).

The office names each document on a line (e.g. «Κίνηση λογαριασμού Eurobank, Σεπτέμβριος 2026»), with an optional
period and note, for one client from its page, or for many through the office API (25 clients a call). The client's
people with the tasks right are told once per request, never per line. With a due date they are reminded as for a
deadline, on the office's days at nine Greek time (reminder_stages, in the deadlines' own reminder pass: no second
scheduler), never after it; lines still open then are told once to the office members who may open them. The client
answers each line with files, ordinary client files under the relay's 30 days, or with «Δεν υπάρχει» and a note, and
the member of staff who asked is told (no second notice while one is unread); the office closes a line it has the
answer to, closes one it needs no longer («Δεν χρειάζεται πια», receiving nothing), or opens it again: a new round,
in which only the files sent from then on answer it. Every function runs inside the client's tenant context; those that
write expect its lock (lock_audit_chain), as every write takes it first."""

import re
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo
from django.http import Http404
from django.utils import timezone
from apps.audit.services import record
from apps.notifications.services import notify, notify_office
from core.errors import DomainError
from core.policy import OFFICE, membership_for
from core.runtime import decrypt_text, encrypt_text
from core.validation import deep_link, text
from .models import DocumentRequest, RequestLine

MOST_LINES = 30
NOTE = 500  # characters of a note, the office's or the client's
ANSWERED = ("sent", "missing")
KEEP_ANSWER = timedelta(
    days=30
)  # the client's words with «Δεν υπάρχει» stay as long as the relay keeps a message
# Fixed words (NOTICE-01): what is asked stays behind sign-in, as every notice's subject does; no link to act from.
REQUEST_NOTICE = "Το γραφείο χρειάζεται κάποια έγγραφα από εσάς. Δείτε ποια στον χώρο σας."
LAPSED_NOTICE = (
    "Έγγραφα που ζητήθηκαν από πελάτη δεν ήρθαν έως την ημερομηνία τους. Δείτε ποια και επικοινωνήστε "
    "με τον πελάτη."
)
# To the member of staff who asked, of the client's answer: the client's name and the line's title,
# both the office's own words, never what the client wrote.
ANSWERED_NOTICE = "Ο πελάτης {client} απάντησε στο αίτημα εγγράφων: {title}."
# To the client's people, when the virus check refused the only files of an answer and the line is theirs again.
RETURNED_NOTICE = (
    "Ένα αρχείο που στείλατε στο γραφείο δεν πέρασε τον έλεγχο ιών. Δείτε ποιο και στείλτε το ξανά."
)
# request-created:<id>, request:<id>:d<days left> and request:<id>:returned:<line>:r<revision> to the client,
# request:<id>:lapsed (and request:<id>:lapsed:<line>:r<revision> for a line returned after the date) to the office,
# and request-answered:<line id>:<answer's audit record> to whoever asked; a push copy adds its binding's id
# (notifications.notify).
KEY = re.compile(r"^request(?:-created)?:([0-9a-f-]{36})(?::(d[0-9]+|lapsed))?(?::|$)")
ANSWER_KEY = "request-answered:"
# The client's «στείλτε το ξανά» and the office's notice of a line returned after its date: (line, its revision).
RETURNED = re.compile(r"^request:[0-9a-f-]{36}:(?:returned|lapsed):([0-9a-f-]{36}):r([0-9]+)(?::|$)")


def told():
    """The client's people told of a request and its reminders: those with the tasks right that the lines need, the
    owner among them when they hold it (NOTICE-02: never someone the page would not show them to)."""
    from apps.businesses.models import Membership

    return [
        member
        for member in Membership.objects.filter(active=True)
        .exclude(role__in=OFFICE)
        .select_related("person")
        .order_by("created_at")
        if "tasks" in member.rights
    ]


def _tell(event_key, words, item):
    """Returns how many were given a new notice."""
    from .agenda import stands_on

    # The first page with its calendar open on the day the request stands on; a link grown old opens the month as it
    # is.
    day = stands_on(item.due_at, timezone.localdate())
    path = deep_link(item.business_id, f"?day={day:%Y-%m-%d}#calendar")
    return sum(bool(notify(member.person, event_key, words, path)) for member in told())


def _lines(value, period="", note=""):
    """The lines as the office's form writes them (one document a line of text) or its systems send them (titles, or
    {"title", "period", "note"}); `period` and `note` for a line that names none."""
    from core.validation import period as checked_period

    if isinstance(value, str):
        value = [part.strip() for part in value.splitlines() if part.strip()]
    if not isinstance(value, list) or not 1 <= len(value) <= MOST_LINES:
        raise DomainError("lines_required", f"Γράψτε από 1 έως {MOST_LINES} έγγραφα, ένα σε κάθε γραμμή.")
    lines = []
    for item in value:
        item = {"title": item} if isinstance(item, str) else item
        if not isinstance(item, dict):
            raise DomainError(
                "invalid_line", "Κάθε έγγραφο είναι ένας τίτλος, με περίοδο και σημείωση αν χρειάζεται."
            )
        title = text(item.get("title") or "", 180, "line_too_long").strip()
        if not title:
            raise DomainError("lines_required", f"Γράψτε από 1 έως {MOST_LINES} έγγραφα, ένα σε κάθε γραμμή.")
        when = text(item.get("period") or period or "", 7, "invalid_period").strip()
        if when:
            try:
                checked_period(when)
            except DomainError:
                raise DomainError(
                    "invalid_period", "Περίοδος: μήνας (2026-09), τρίμηνο (2026-Q3) ή χρήση (2026)."
                )
        lines.append((title, when, text(item.get("note") or note or "", NOTE, "note_too_long").strip()))
    return lines


KEY_REUSED = (
    "Αυτό το κλειδί (key) ονομάζει ήδη άλλο αίτημα εγγράφων του πελάτη. "
    "Δώστε σε κάθε αίτημα το δικό του κλειδί."
)


def _same_request(prior, made, data):
    """Whether `data` asks again for the request `prior` (the same key sent again) or names another one with its key:
    other documents, another date or other reminder days. Another request under a used key was answered with the
    first, and the client never saw the new documents; a deadline in the
    same case is refused the same way (obligations.same_request). Reminder days given the first time and left out
    the second are another instruction too: «no reminders» sent again without the field read as the same request. The
    creation record says whether the days were given, as a deadline's does; a request made before it said so is
    compared as before."""
    from apps.audit.models import AuditEvent
    from .services import due_from, reminder_days

    asked = _lines(data.get("lines"), data.get("period") or "", data.get("note") or "")
    stored = [
        (line.title, line.period, decrypt_text(line.note_enc, "request-note", line.business_id, line.id))
        for line in made
    ]
    due = due_from(data) if data.get("due_date") or data.get("due_at") else None
    if asked != stored or due != prior.due_at:
        return False
    if not due:
        return True  # no day, so no reminders either way
    given = data.get("reminders")
    if given is not None and given != "":
        return list(prior.reminder_days) == reminder_days(given)
    created = (
        AuditEvent.objects.filter(event="request.created", object_id=str(prior.id)).only("metadata").first()
    )
    meta = created.metadata if created and isinstance(created.metadata, dict) else {}
    return meta.get("explicit_reminders") is not True


def ask(data, actor, key=""):
    """A request for the client: `lines`, with `period` and `note` for those that name none (the office's form), and
    optionally `due_date` (or `due_at`) with `reminders`, days before it (the office's own days without them). `key`:
    the office's automation's name for it, so a retry is answered with the first, and another request under it is
    refused (key_reused). The client's people with the tasks right are told once. Returns the request, its lines and
    whether it is new."""
    from core.tenancy import current_scope
    from .services import QUIET_AFTER_NOTICE, due_from, next_reminder, office_reminders, reminder_days

    key = text(key or "", 80, "invalid_key").strip()
    if key:
        prior = DocumentRequest.objects.filter(external_key=key).first()
        if prior:
            made = list(RequestLine.objects.filter(request=prior).order_by("position"))
            if not _same_request(prior, made, data):
                raise DomainError("key_reused", KEY_REUSED, 409)
            return prior, made, False
    lines = _lines(data.get("lines"), data.get("period") or "", data.get("note") or "")
    now = timezone.now()
    due = due_from(data) if data.get("due_date") or data.get("due_at") else None
    if due and due <= now:
        raise DomainError("due_date_passed", "Η ημερομηνία έχει περάσει.")
    given = data.get("reminders")
    days = [] if not due else office_reminders() if given is None or given == "" else reminder_days(given)
    item = DocumentRequest(
        created_by=actor,
        due_at=due,
        external_key=key,
        reminder_days=days,
        next_reminder_at=next_reminder(due, now + QUIET_AFTER_NOTICE, days) if due else None,
    )
    item.business_id = current_scope().business_id
    item.save()
    made = []
    for position, (title, period, note) in enumerate(lines):
        line = RequestLine(request=item, position=position, title=title, period=period)
        line.business_id = item.business_id
        if note:
            line.note_enc = encrypt_text(note, "request-note", item.business_id, line.id)
        line.save()
        made.append(line)
    _tell(f"request-created:{item.id}", REQUEST_NOTICE, item)
    # With a key, whether the reminder days were given: a retry that leaves them out is compared with it
    # (_same_request).
    said = {"key": key, "explicit_reminders": bool(due) and given is not None and given != ""} if key else {}
    record("request.created", item.id, actor, {"lines": len(made), **said})
    return item, made, True


def visible(rights, lines=None):
    """The lines a person with these rights sees: the tasks right opens them, as it opens the deadlines."""
    lines = RequestLine.objects.all() if lines is None else lines
    return lines if "tasks" in rights else lines.none()


def current(rights, closed=0, viewer=None, most=None, after=None, answers=True):
    """The lines not closed, oldest request first (the first `most`, those after the line `after` for the next page),
    then the `closed` ones closed most recently, as present() gives them."""
    from django.db.models import Q

    lines = visible(rights).select_related("request")
    waiting = lines.exclude(status="closed")
    if after is not None:
        mark = lines.filter(id=after).values_list("request__created_at", "request_id", "position").first()
        if mark is None:
            raise DomainError("invalid_cursor", status=400)
        at, request, position = mark
        waiting = waiting.filter(
            Q(request__created_at__gt=at)
            | Q(request__created_at=at, request_id__gt=request)
            | Q(request__created_at=at, request_id=request, position__gt=position)
        )
    shown = list(waiting.order_by("request__created_at", "request_id", "position")[:most])
    if closed:
        shown += list(lines.filter(status="closed").order_by("-closed_at")[:closed])
    return present(shown, viewer, names="documents" in rights, answers=answers)


def _usable(ids):
    """The files that still count for a line: on the server, not withdrawn, and neither refused by the virus check nor
    left by one that stopped for good (SCAN_STOPPED: «στείλτε το ξανά»). One still being checked counts until its
    check ends (file_failed)."""
    from apps.documents.models import Document
    from apps.documents.services import SCAN_STOPPED

    return (
        Document.objects.filter(id__in=ids, withdrawn=False, purged_at__isnull=True)
        .exclude(scan_state="rejected")
        .exclude(scan_detail=SCAN_STOPPED)
    )


def _taken(ids):
    """The files of a round that reached the office: checked clean and not withdrawn, on the server or gone after
    their days (the office had them while they were kept). A line answered with files and none of these has given
    the office nothing: «Κλείσιμο» does not receive it (settle), and it goes back (return_unanswered)."""
    from apps.documents.models import Document

    return Document.objects.filter(id__in=ids, withdrawn=False, scan_state="clean")


def _check(scan_state, scan_detail):
    """A file's virus check for its line: "clean", "failed" (refused, or stopped for good) or "pending"."""
    from apps.documents.services import SCAN_STOPPED

    if scan_state == "clean":
        return "clean"
    return "failed" if scan_state == "rejected" or scan_detail == SCAN_STOPPED else "pending"


def _checking(status, checks):
    """Whether a line answered with files is still only being checked: none of them clean yet, one still to come.
    Then it reads «Ελέγχεται» and is not yet counted as answered for the office to close."""
    return status == "sent" and "clean" not in checks and "pending" in checks


def said_missing(line):
    """When and by whom «Δεν υπάρχει» was said on the line, or None: its own fields, and for a row answered before
    they were kept the answer's, while the line still stands so."""
    if line.missing_at:
        return line.missing_at, line.missing_by_id
    return (line.answered_at, line.answered_by_id) if line.status == "missing" else None


def present(lines, viewer=None, names=True, answers=True):
    """Each line with its due date, whether it is late (still open past it), the office's note, the client's words
    with «Δεν υπάρχει» and whose they are (`said_by_id`), and the files sent against it that are still on the server.
    `checking`: answered with files that are all still being checked; `failed`: with the client again after the check
    refused what was sent. For one of the client's people (`viewer`), their own files only, as «Ο φάκελός σας» shows
    them, and how many a co-worker sent (`shared`); without the documents right (`names`), only how many."""
    from apps.documents.models import Document

    lines = list(lines)
    ids = [document for line in lines for document in (*line.document_ids, *line.earlier_ids)]
    known = list(Document.objects.filter(id__in=ids, withdrawn=False).defer("text_enc")) if ids else []
    files = {str(d.id): d for d in known if d.purged_at is None}
    taken = {str(d.id) for d in known if d.scan_state == "clean"}  # as _taken(): also once their days passed
    now = timezone.now()
    for line in lines:
        line.due_at = line.request.due_at
        line.late = line.status == "open" and bool(line.due_at) and line.due_at <= now
        line.note = decrypt_text(line.note_enc, "request-note", line.business_id, line.id)
        line.answer = (
            decrypt_text(line.answer_enc, "request-answer", line.business_id, line.id) if answers else None
        )
        line.files = [files[document] for document in line.document_ids if document in files]
        # Sent before the office opened the line again: its history, shown apart.
        line.earlier = [files[document] for document in line.earlier_ids if document in files]
        checks = [_check(file.scan_state, file.scan_detail) for file in line.files]
        line.checking = _checking(line.status, checks)
        line.failed = line.status == "open" and "failed" in checks
        line.mark = mark(line)  # what the office's page sends back with a close or an opening again
        # «Κλείσιμο» is of an answer that stands and that the office can see whole: not while a file is still
        # being checked, nor of files none of which passed the check (settle).
        line.closable = (
            line.status in ANSWERED
            and "pending" not in checks
            and (line.status == "missing" or not taken.isdisjoint(line.document_ids))
        )
        said = said_missing(line)
        line.said_by_id = said[1] if said else None
        line.shared = 0
        if viewer is not None or not names:
            own = [document for document in line.files if names and document.uploaded_by_id == viewer.pk]
            line.files, line.shared = own, len(line.files) - len(own)
            line.earlier = [d for d in line.earlier if names and d.uploaded_by_id == viewer.pk]
    return lines


def tally(lines, now):
    """[(status, due_at)] of the lines not closed, as numbers, each line counted once: waiting for the client within
    its date (or with none), past it, and answered for the office to close (core/digest.py, core/office.py), as the
    deadlines count late apart from soon."""
    late = sum(1 for status, due in lines if status == "open" and due and due <= now)
    return {
        "requests_open": sum(1 for status, _due in lines if status == "open") - late,
        "requests_late": late,
        "requests_answered": sum(1 for status, _due in lines if status in ANSWERED),
    }


def waiting():
    """The lines not closed, as tally() takes them. One answered with files that are all still being checked is
    "checking", which tally() counts nowhere: it is the client's no longer and not yet the office's to close."""
    from apps.documents.models import Document

    rows = list(
        RequestLine.objects.exclude(status="closed").values_list("status", "request__due_at", "document_ids")
    )
    sent = [document for status, _due, documents in rows if status == "sent" for document in documents]
    checks = (
        {
            str(ident): _check(state, detail)
            for ident, state, detail in Document.objects.filter(
                id__in=sent, withdrawn=False, purged_at__isnull=True
            ).values_list("id", "scan_state", "scan_detail")
        }
        if sent
        else {}
    )
    return [
        (
            "checking" if _checking(status, [checks[d] for d in documents if d in checks]) else status,
            due,
        )
        for status, due, documents in rows
    ]


def _line(line_id):
    line = RequestLine.objects.select_for_update().filter(id=line_id).first()
    if not line:
        raise Http404
    return line


def _client(user, right="tasks"):
    member = membership_for(user, right)
    if member.role in OFFICE:
        raise DomainError(
            "requests_answered_by_client",
            "Απαντά ο πελάτης. Το γραφείο κλείνει ή ανοίγει ξανά κάθε έγγραφο από τη σελίδα του πελάτη.",
            403,
        )
    if "tasks" not in member.rights:
        raise Http404
    return member


def send_files(user, line_id, uploads, revision=None):
    """Files the client sends against a line: ordinary client files (documents.receive_file), checked for viruses and
    kept under the relay's 30 days. The same file again on the line is the one already there (a retry after a lost
    answer). Answered by the client's people with the tasks right; sending a file takes the documents right too, as
    «Ο φάκελός σας» does. Sent from a page shown before the line last changed (`revision`: the office closed it and
    opened it again, or someone answered it since), it is refused, as «Δεν υπάρχει» is.
    «Δεν υπάρχει» said before, and its words, stay for their own 30 days: the line returns to it if the virus check
    refuses these files (file_failed)."""
    from apps.documents.services import receive_file

    _client(user, "documents")
    if not uploads:
        raise DomainError("file_required", "Επιλέξτε ένα ή περισσότερα αρχεία.")
    line = _line(line_id)
    if line.status == "closed":
        raise DomainError("request_closed", "Το γραφείο έκλεισε αυτό το έγγραφο.", 409)
    # Only a copy still usable counts: one the relay purged, withdrew, the scan refused or whose scan stopped for good
    # (SCAN_STOPPED: «στείλτε το ξανά») is sent afresh.
    # Of every round: the same file again on a line the office opened again is no new answer.
    have = set(_usable([*line.document_ids, *line.earlier_ids]).values_list("sha256", flat=True))
    fresh = [
        upload
        for upload in uploads
        if getattr(upload, "staged", None) is None or upload.staged.sha256 not in have
    ]
    line.added = 0  # how many new files this sending brought, for the words of the answer (request_files)
    now_there = set(_usable(line.document_ids).values_list("sha256", flat=True))
    if (
        not fresh
        and line.status in ANSWERED
        # A file of an earlier round alone is no answer to this one: the line stood «Δεν υπάρχει» while the client
        # read that the file had been sent.
        and any(upload.staged.sha256 in now_there for upload in uploads)
    ):
        # The same files again: a retry after a lost answer is the answer already given. Known before the page's age
        # is judged: the answer it repeats is what moved the line on.
        return line
    _same_revision(line, revision)
    if not fresh:
        # On a line the office opened again they are no new answer.
        raise DomainError(
            "files_already_sent",
            "Το γραφείο έχει ήδη αυτά τα αρχεία για αυτό το έγγραφο. Στείλτε άλλο "
            "αρχείο ή πατήστε «Δεν υπάρχει».",
            409,
        )
    added = []
    for upload in fresh:
        staged = getattr(upload, "staged", None)
        if staged is not None and staged.sha256 in have:
            continue  # the same file twice in one sending
        document = receive_file(upload, user, source="client")
        have.add(document.sha256)
        added.append(str(document.id))
    line.document_ids = [*line.document_ids, *added]
    if line.status == "missing" and not line.missing_at:
        # «Δεν υπάρχει» said before its time and person were kept apart: they are the answer's, kept now, before
        # these files take the answer's place.
        line.missing_at, line.missing_by = line.answered_at, line.answered_by
    line.status, line.answered_at, line.answered_by = "sent", timezone.now(), user
    line.revision += 1  # a page from before this answer neither answers nor closes the line
    line.save()
    _tell_maker(line, record("request.files_sent", line.id, user, {"files": added}))
    line.added = len(added)
    return line


def say_missing(user, line_id, note="", revision=None):
    """«Δεν υπάρχει», with the client's words if any, on a line still open. Said again by the same person with the same
    words, it is the same answer, whatever page sent it; said from a page
    shown before the line last changed (`revision`), it is refused, and so is another answer to a line already
    answered."""
    _client(user)
    note = text(note or "", NOTE, "note_too_long").strip()
    line = _line(line_id)
    said = said_missing(line)
    if (
        line.status == "missing"
        and said[1] == user.pk
        and note
        == (
            decrypt_text(line.answer_enc, "request-answer", line.business_id, line.id)
            if line.answer_enc
            else ""
        )
    ):
        return line
    _same_revision(line, revision)
    if line.status != "open":
        raise DomainError(
            "request_answered",
            "Το έγγραφο αυτό έχει ήδη απαντηθεί. Ανανεώστε τη σελίδα για να δείτε την απάντηση.",
            409,
        )
    now = timezone.now()
    line.status, line.answered_at, line.answered_by = "missing", now, user
    line.missing_at, line.missing_by = now, user  # kept apart: files sent later do not take them
    line.answer_enc = encrypt_text(note, "request-answer", line.business_id, line.id) if note else b""
    line.revision += 1  # a page from before this answer neither answers nor closes the line
    line.save()
    _tell_maker(line, record("request.missing", line.id, user, {"note": bool(note)}))
    return line


def _tell_maker(line, entry):
    """The member of staff who made the request, of the client's answer to one of its lines (`entry`, the answer's
    audit record): one notice per answer, several files sent at once being one answer, and none while an earlier one
    of theirs about this client is still unread, so a client answering ten lines in a row is one notice and the
    client's page shows them all. Only while they handle the client with the tasks right; by the office's channels,
    within the client's quiet hours, as notify_office. A request made through the office's API or connector has the
    assistant as its maker, who reads no notices: nobody else is told, the start page and the API count the answers."""
    from apps.businesses.models import Business, Membership
    from apps.notifications.models import Notification
    from apps.notifications.services import current_office_member

    maker = DocumentRequest.objects.filter(id=line.request_id).values_list("created_by_id", flat=True).first()
    member = (
        Membership.objects.filter(person_id=maker, active=True, role__in=OFFICE)
        .select_related("person")
        .first()
    )
    if (
        member is None
        or member.person.agent
        or "tasks" not in member.rights
        or not current_office_member(member)
    ):
        return
    if (
        Notification.objects.filter(
            recipient_id=maker, channel="inapp", opened_at__isnull=True, event_key__startswith=ANSWER_KEY
        )
        .exclude(status="cancelled")
        .exists()
    ):
        return
    words = ANSWERED_NOTICE.format(client=Business.objects.get(id=line.business_id).name, title=line.title)
    notify(
        member.person,
        f"{ANSWER_KEY}{line.id}:{entry.id}",
        words,
        deep_link(line.business_id, "office/asked/"),
        channels=["inapp", "email", "push"],
    )


def answer_cancelled(notification, member):
    """Whether the office's notice of a client's answer that waited (quiet hours, a provider outage) goes no more
    (NOTICE-03): once its person lacks the tasks right, or the line no longer stands answered (closed, or opened again
    for the client)."""
    line_id = notification.event_key.removeprefix(ANSWER_KEY).split(":", 1)[0]
    return (
        "tasks" not in member.rights
        or not RequestLine.objects.filter(id=line_id, status__in=ANSWERED).exists()
    )


def mark(line):
    """What the office's page and systems carry of a line (`revision` to them): one more at every change of it, the
    ends of its files' virus checks included. Two counters that only grow, so the same sum is the same line."""
    return line.revision + line.checked


def _same_revision(line, revision, current=None):
    """`revision` must be the line's (`current`: the office's mark of it; by default the line's own revision, which
    the client's forms carry): an older one is a page or a retry from before a close, an opening again or an answer,
    which must not answer or close the line as it stands now. Every answer and close sends it; one without it (a page
    from before it was asked, an automation's earlier call) is refused too, never taken as current."""
    if revision in (None, ""):
        raise DomainError("revision_required", "Ανανεώστε τη σελίδα και δοκιμάστε ξανά.")
    try:
        stale = int(revision) != (line.revision if current is None else current)
    except (TypeError, ValueError):
        raise DomainError("invalid_revision", "Ανανεώστε τη σελίδα και δοκιμάστε ξανά.")
    if stale:
        raise DomainError(
            "request_changed",
            "Αυτό το έγγραφο άλλαξε στο μεταξύ. Ανανεώστε τη σελίδα για να δείτε τι ισχύει τώρα.",
            409,
        )


STILL_CHECKED = (
    "Ένα αρχείο αυτού του εγγράφου ελέγχεται ακόμη για ιούς. Κλείστε το όταν τελειώσει ο έλεγχος. Αν το γραφείο "
    "δεν χρειάζεται πια το έγγραφο, πατήστε «Δεν χρειάζεται πια»."
)
NOTHING_RECEIVED = (
    "Ο πελάτης δεν έχει απαντήσει για αυτό το έγγραφο. Αν το γραφείο δεν το χρειάζεται πια, πατήστε «Δεν "
    "χρειάζεται πια»."
)
NOTHING_CLEAN = (
    "Κανένα αρχείο αυτού του εγγράφου δεν πέρασε τον έλεγχο ιών: το γραφείο δεν έχει παραλάβει τίποτα. Αν δεν το "
    "χρειάζεται πια, πατήστε «Δεν χρειάζεται πια»."
)


def _answer_gone(line):
    """The notices of an answer that stands no more, still waiting (quiet hours, an outage), go no more: left queued,
    a new answer brought them back, and while waiting they silenced the notice of another line's answer. One being sent
    goes no more either, if its send is refused and tried again; what was sent is kept. Returns since when they stood,
    None if none waited."""
    from apps.notifications.models import Notification

    waiting = Notification.objects.filter(
        event_key__startswith=f"{ANSWER_KEY}{line.id}:", status__in=["queued", "failed"]
    )
    since = waiting.order_by("created_at").values_list("created_at", flat=True).first()
    waiting.update(status="cancelled")
    return since


def settle(user, line_id, action, revision=None):
    """The office's three acts on a line. "close": it has the client's answer, the files sent in this round, which it
    then holds as received, or «Δεν υπάρχει»; refused while one of those files is still being checked for viruses
    (the page cannot show it yet, and a refusal after the close reached nobody), and on a line with no answer.
    "drop": it needs the document no longer; the line closes and nothing is received, whatever was sent. "reopen": it
    asks again; the files sent so far become the line's history and only what the client sends from then on answers
    it; the request's reminders then go on until its date. The same again changes nothing; an act sent with an
    older `revision` than the line's mark is refused: the page it came from does not show the line as it is, the
    client's latest answer and the result of each file's check included, so it neither takes a file the office never
    saw nor stops the notice of it."""
    from .services import next_reminder

    membership_for(user, "tasks", office=True)
    if action not in ("close", "drop", "reopen"):
        raise DomainError("invalid_action", "Επιλέξτε «Κλείσιμο», «Δεν χρειάζεται πια» ή «Άνοιγμα ξανά».")
    line = _line(line_id)
    now = timezone.now()
    closing = action != "reopen"
    if line.status != ("closed" if closing else "open"):
        _same_revision(line, revision, mark(line))
    if closing and line.status != "closed":
        if action == "close":
            from apps.documents.models import Document

            sent = Document.objects.filter(
                id__in=line.document_ids, withdrawn=False, purged_at__isnull=True
            ).values_list("scan_state", "scan_detail")
            if any(_check(state, detail) == "pending" for state, detail in sent):
                raise DomainError("request_checking", STILL_CHECKED, 409)
            if line.status not in ANSWERED:
                raise DomainError("nothing_received", NOTHING_RECEIVED, 409)
            if line.status == "sent" and not _taken(line.document_ids).exists():
                # Every file of the answer was refused by the check: nothing to receive. file_failed returns such
                # a line when the check ends; one whose check ended before that rule stood «Στάλθηκε» and closed
                # as received, until the sweep returns it (return_unanswered).
                raise DomainError("nothing_received", NOTHING_CLEAN, 409)
            line.closed_as = "missing" if line.status == "missing" else "received"
            if line.document_ids:
                Document.objects.filter(
                    id__in=line.document_ids,
                    source="client",
                    scan_state="clean",
                    purged_at__isnull=True,
                    office_accepted=False,
                ).update(office_accepted=True, accepted_by=user, accepted_at=now, updated_at=now)
        else:
            line.closed_as = "dropped"
        line.status, line.closed_at, line.closed_by = "closed", now, user
    elif action == "reopen" and line.status != "open":
        line.status, line.closed_at, line.closed_by, line.answer_enc = "open", None, None, b""
        line.closed_as = ""
        line.missing_at, line.missing_by = None, None  # «Δεν υπάρχει» goes with its words: asked anew
        # A new round: what was sent before is its history (present: `earlier`), and no answer to what is asked now.
        line.earlier_ids, line.document_ids = [*line.earlier_ids, *line.document_ids], []
        item = DocumentRequest.objects.select_for_update().get(id=line.request_id)
        if item.due_at and item.due_at > now:
            item.next_reminder_at = next_reminder(item.due_at, now, item.reminder_days)
            item.save(update_fields=["next_reminder_at", "updated_at"])
    else:
        return line
    line.revision += 1
    line.save()
    since = _answer_gone(line)
    record(
        "request.closed" if closing else "request.reopened",
        line.id,
        user,
        {"as": line.closed_as} if closing else None,
    )
    if since:
        _tell_of_another(line, since)
    return line


def file_checked(document):
    """Under the client's lock, when the virus check of a client's file ended clean (documents.apply_scan): every
    line it was sent for moves on for the office, whose page showed it «Ελέγχεται» and could not open it."""
    from django.db.models import F

    RequestLine.objects.filter(document_ids__contains=[str(document.id)]).update(
        checked=F("checked") + 1, updated_at=timezone.now()
    )


def file_failed(document):
    """Under the client's lock, when the virus check refused a client's file or stopped on it for good
    (documents.apply_scan, scan_interrupted): a line answered with nothing else usable is not answered. It returns to
    «Δεν υπάρχει» where that was said before, with its words while they are kept, and to the client otherwise: told at
    once and reminded on the request's days while its date is ahead; once that has passed nothing reaches the client,
    and the office is told instead, as for a request that lapses. The line's other files stay as they are, and one of
    them still usable keeps it answered: one of this round. A file the office received before it opened the line again
    is the line's history and answers nothing."""
    now, returned = timezone.now(), False
    for line in RequestLine.objects.select_for_update().filter(document_ids__contains=[str(document.id)]):
        line.checked += 1  # the office's page that showed the file «Ελέγχεται» is from before
        if line.status != "sent" or _usable(line.document_ids).exists():
            # Closed as no longer needed, or answered by another file of this round: only the office's mark moves.
            line.save(update_fields=["checked", "updated_at"])
            continue
        returned = True
        _return(line, now, document.id)
    if returned:
        from core.digest import refresh_after_change

        refresh_after_change()  # the office's start page counts the line as it now stands


def _return(line, now, file_id):
    """A line answered with nothing usable goes back (file_failed, return_unanswered): to «Δεν υπάρχει» where that
    was said before, to the client otherwise. The client's people are told to send the file again in both cases:
    whoever sent a file after «Δεν υπάρχει» had read that it reached the office, and nothing told them it did not.
    Reminders follow only where the line waits for the client again."""
    from .services import QUIET_AFTER_NOTICE, next_reminder

    if line.missing_at:
        line.status, line.answered_at, line.answered_by = "missing", line.missing_at, line.missing_by
    else:
        line.status, line.answered_at, line.answered_by = "open", None, None
    line.revision += 1  # a page that showed it sent is from before
    line.save()
    record(
        "request.returned",
        line.id,
        metadata={"to": line.status, "file": str(file_id)},
        actor_kind="automation",
    )
    if line.status == "open":
        # No longer answered: the notice of that answer, still waiting, goes no more, and stood for the answers
        # after it, which made none of their own. Where «Δεν υπάρχει» stands
        # again the line is still answered, for the office to close: whoever asked was told of that answer.
        since = _answer_gone(line)
        if since:
            _tell_of_another(line, since)
    item = DocumentRequest.objects.select_for_update().get(id=line.request_id)
    if item.due_at and item.due_at <= now:
        notify_office(
            f"request:{item.id}:lapsed:{line.id}:r{line.revision}",
            LAPSED_NOTICE,
            deep_link(item.business_id, "office/asked/"),
            lambda member: "tasks" in member.rights,
        )
        return
    if line.status == "open" and item.due_at:
        item.next_reminder_at = next_reminder(item.due_at, now + QUIET_AFTER_NOTICE, item.reminder_days)
        item.save(update_fields=["next_reminder_at", "updated_at"])
    _tell(f"request:{item.id}:returned:{line.id}:r{line.revision}", RETURNED_NOTICE, item)


def return_unanswered():
    """In the sweep's hourly round, under the client's lock, never while the client is read-only: a line that stands
    «Στάλθηκε» though the virus check refused every file sent for it, or stopped on it for good, goes back as
    file_failed sends one back when a check ends. A line whose check had ended before
    that rule kept standing «Στάλθηκε» through the upgrade, was counted as answered, could be closed as received, and
    the client was never asked again. A line with a file still being checked,
    or with one that passed (whether or not its days on the server are over), is left as it is. Returns how many
    went back."""
    from apps.documents.models import Document

    lines = list(RequestLine.objects.select_for_update().filter(status="sent"))
    ids = [document for line in lines for document in line.document_ids]
    if not ids:
        return 0
    checks = {
        str(ident): _check(state, detail)
        for ident, state, detail in Document.objects.filter(id__in=ids, withdrawn=False).values_list(
            "id", "scan_state", "scan_detail"
        )
    }
    now, returned = timezone.now(), 0
    for line in lines:
        of_line = [checks[document] for document in line.document_ids if document in checks]
        if "failed" not in of_line or "clean" in of_line or "pending" in of_line:
            continue
        failed = [document for document in line.document_ids if checks.get(document) == "failed"]
        _return(line, now, failed[-1])
        returned += 1
    if returned:
        from core.digest import refresh_after_change

        refresh_after_change()
    return returned


def _tell_of_another(line, since):
    """A notice cancelled with its line had stood for the answers after it, which made none of their own: the latest
    of them still answered gets one. They are
    the answers since the maker's first notice after the last one they opened: a replacement stands for those too, so
    its own later time never drops one."""
    from django.db.models import Max
    from apps.audit.models import AuditEvent
    from apps.notifications.models import Notification

    maker = DocumentRequest.objects.filter(id=line.request_id).values_list("created_by_id", flat=True).first()
    mine = Notification.objects.filter(recipient_id=maker, channel="inapp", event_key__startswith=ANSWER_KEY)
    seen = mine.aggregate(at=Max("opened_at"))["at"]
    first = (
        (mine.filter(created_at__gt=seen) if seen else mine)
        .order_by("created_at")
        .values_list("created_at", flat=True)
        .first()
    )
    since = min(since, first) if first else since
    other = (
        RequestLine.objects.filter(status__in=ANSWERED, answered_at__gte=since, request__created_by_id=maker)
        .exclude(id=line.id)
        .order_by("-answered_at")
        .first()
    )
    entry = (
        other
        and AuditEvent.objects.filter(
            object_id=str(other.id), event__in=["request.files_sent", "request.missing"]
        )
        .order_by("-sequence")
        .first()
    )
    if entry:
        _tell_maker(other, entry)


def _open(item):
    return RequestLine.objects.filter(request=item, status="open").exists()


def reminder_words(item, now):
    """What a reminder says, by how far the due date is: (stage, words), as obligations.reminder_notice."""
    athens = ZoneInfo("Europe/Athens")
    left = max(0, (item.due_at.astimezone(athens).date() - now.astimezone(athens).date()).days)
    when = "Σήμερα" if left == 0 else "Αύριο" if left == 1 else f"Σε {left} ημέρες"
    return f"d{left}", f"{when} λήγει η προθεσμία για έγγραφα που ζήτησε το γραφείο. Δείτε ποια λείπουν."


def reminders(now):
    """In the deadlines' reminder pass (obligations.reminders), under the client's lock: each request's reminders on
    its days, said as things stand then, only while a line waits for the client, never on its date unless the office
    chose that day (0) and never after it. Returns the reminders made."""
    from .services import next_reminder

    made = 0
    for item in DocumentRequest.objects.select_for_update().filter(
        next_reminder_at__lte=now, due_at__isnull=False
    ):
        if now < item.due_at and _open(item):
            stage, words = reminder_words(item, now)
            if stage != "d0" or 0 in item.reminder_days:  # late from an earlier day: never as one on its date
                made += bool(_tell(f"request:{item.id}:{stage}", words, item))
        item.next_reminder_at = next_reminder(item.due_at, now, item.reminder_days)
        item.save(update_fields=["next_reminder_at", "updated_at"])
    return made


def lapse(now):
    """In every sweep, under the client's lock, also while the client is read-only, as a lapsed deadline reaches the
    office through scan_for_alerts: once a request's date has passed, the office members who may open it are told once
    if lines are still open; and the client's words with «Δεν υπάρχει» leave after 30 days."""
    for item in DocumentRequest.objects.select_for_update().filter(due_at__lte=now, lapsed_at__isnull=True):
        if _open(item):
            notify_office(
                f"request:{item.id}:lapsed",
                LAPSED_NOTICE,
                deep_link(item.business_id, "office/asked/"),
                lambda member: "tasks" in member.rights,
            )
        item.lapsed_at = now
        item.save(update_fields=["lapsed_at", "updated_at"])
    # By when they were said: files sent since, which move the answer's time on, do not keep them longer.
    from django.db.models import Q

    kept = now - KEEP_ANSWER
    RequestLine.objects.filter(
        Q(missing_at__lte=kept) | Q(missing_at__isnull=True, answered_at__lte=kept)
    ).exclude(answer_enc=b"").update(answer_enc=b"")


def valid_until(notification, item=None):
    """When a request's notice to the client stops being true: its due date, and a reminder's the end of its own day
    in Athens (its words count the days from it). None without a date, and for the office's notice."""
    found = KEY.match(notification.event_key)
    if not found or found[2] == "lapsed":
        return None
    item = item or DocumentRequest.objects.filter(id=found[1]).first()
    if item is None or item.due_at is None:
        return None
    until = item.due_at
    if found[2]:
        athens = ZoneInfo("Europe/Athens")
        day = item.due_at.astimezone(athens).date() - timedelta(days=int(found[2][1:]))
        until = min(until, datetime.combine(day + timedelta(days=1), time(), athens))
    return until


def cancelled(notification, member, request_id):
    """Whether a request's notice that waited (quiet hours, a provider outage) goes no more (NOTICE-03, EGRESS-02):
    once its person lacks the tasks right, or no line waits for the client any more; to the client, also from its due
    date on (nothing reaches a client after it), a reminder from the end of its own day."""
    item = DocumentRequest.objects.filter(id=request_id).first()
    if item is None or "tasks" not in member.rights:
        return True
    returned = RETURNED.match(notification.event_key)
    if returned:
        # «Στείλτε το ξανά» is of one line as it stood then, waiting for the client or back at «Δεν υπάρχει»: sent
        # again since, closed, or returned once more (which has its own notice), it goes no more, also while
        # another line of the request still waits.
        if not RequestLine.objects.filter(
            id=returned[1], status__in=("open", "missing"), revision=int(returned[2])
        ).exists():
            return True
    elif not _open(item):
        return True
    if member.role in OFFICE:
        return False
    until = valid_until(notification, item)
    return bool(until) and timezone.now() >= until


def for_api(rights, most=100, after=None):
    """The first `most` lines not closed (after the line `after`), and the line to continue after when there are
    more, as the office API gives them (core/office_api.py): titles and the office's
    own notes, never the client's words (KEY-04); the files the client sent, still on the server, by id with their
    virus check (`clean` downloads with content:read; `quarantined` waits for it; `rejected` never will, nor
    `scan_stopped`, a file whose check stopped for good: the office asks the client for a new copy)."""
    from apps.documents.services import scan_word

    lines = current(rights, most=most + 1, after=after, answers=False)  # the client's words are not given
    more = len(lines) > most
    return [
        {
            "id": str(line.id),
            "request": str(line.request_id),
            "key": line.request.external_key or None,
            "title": line.title,
            "period": line.period or None,
            "note": line.note or None,
            "status": line.status,
            "revision": line.mark,
            "due_at": line.due_at.isoformat() if line.due_at else None,
            "late": line.late,
            "asked_at": line.created_at.isoformat(),
            "answered_at": line.answered_at.isoformat()
            if line.answered_at and line.status != "open"
            else None,
            "files": [{"id": str(document.id), "state": scan_word(document)} for document in line.files],
            # Sent before the office opened the line again: its history, no answer to what is asked now.
            "earlier_files": [
                {"id": str(document.id), "state": scan_word(document)} for document in line.earlier
            ],
        }
        for line in lines[:most]
    ], str(lines[most - 1].id) if more else None
