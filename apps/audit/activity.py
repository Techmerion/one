"""The activity record of one client, for the office's administrators and its agent: who opened, read or downloaded
which file (a ZIP of chosen files too), uploads, messages (never their words) and the AI's automatic replies,
approvals, payments and deadlines, people, rights and devices, the security switches, and the office API's reads, each
at the time the audit chain vouches for (history._at).

It is read from the chain a page at a time, newest first by its sequence, so a year of a busy client leaves in short
transactions: which events, without the client's write lock (events), then the release gate (lines). Each line obeys
the reader's current rights at the client, by the same rules as the office's pages (RIGHTS-01): an event about
something they may not open now is left out, title and all. The office's administrators export it from the client's
office page as a CSV for Excel (core/views.py activity_export); the office's automations and agent read it with a key
that allows `activity:read` (core/office_api.py)."""

import csv
import io
import uuid
from datetime import datetime, time, timedelta
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime
from core.errors import DomainError
from core.policy import OFFICE
from .history import OPENED, _at
from .models import AuditEvent

DEFAULT_DAYS = 90
PAGE = 500  # events in one short transaction: one part of the export
STEP = 2000  # rows of the chain one query looks at, newest first
PERIOD_HELP = (
    "Η περίοδος δίνεται με ημερομηνίες ΕΕΕΕ-ΜΜ-ΗΗ (ή στιγμές με τη ζώνη ώρας τους), η αρχή πριν από το τέλος."
)
TOO_LONG = "Έως ένα έτος σε κάθε εξαγωγή."
REFUSED = {
    "invalid_period": PERIOD_HELP,
    "period_too_long": TOO_LONG,
}  # said on the client's page after a refusal
HEADERS = ("Ώρα", "Ποιος", "Ενέργεια", "Τι", "Συσκευή")
BOM = chr(0xFEFF)  # the mark Excel needs to read the file as UTF-8

# Devices, people and the security switches: the client's security changes (GET api/office/clients/<ΑΦΜ>/security/).
# Event: (what it is called, what it is about).
SECURITY = {
    "device.activated": ("Ενεργοποίηση συσκευής", "device"),
    "device.revoked": ("Κλείδωμα συσκευής", "device"),
    "device.replaced": ("Αντικατάσταση συσκευής", "device"),
    "device_access.revoked": ("Κλείδωμα συσκευής", "access"),
    "device_access.carried_over": ("Πρόσβαση από νέα συσκευή", "access"),
    "device.requested": ("Αίτημα για νέα συσκευή", "member"),
    "device.activation_requested": ("Σύνδεσμος για νέα συσκευή", "link"),
    "invitation.created": ("Πρόσκληση", "link"),
    "invitation.renewed": ("Νέα πρόσκληση", "link"),
    "invitation.reused": ("Δεύτερη χρήση συνδέσμου ενεργοποίησης", "link"),
    "membership.updated": ("Αλλαγή δικαιωμάτων ή αφαίρεση", "member"),
    "office.assigned": ("Πρόσβαση του γραφείου", "member"),
    "office.unassigned": ("Αφαίρεση πρόσβασης του γραφείου", "member"),
    "office.role_followed": ("Αλλαγή ρόλου στο γραφείο", "member"),
    "security.changed": ("Αλλαγή ρυθμίσεων ασφαλείας", None),
}
# Everything the record shows. The rest of the chain (notices, the relay, AI jobs, alerts) is the server's own work.
ACTIONS = {
    "document.view": (OPENED["document.view"], "file"),
    "document.download": (OPENED["document.download"], "file"),
    "bank_pack.downloaded": ("Λήψη (ZIP)", "file"),  # «Λήψη όλων (ZIP)»: a line for each file in it
    "publication.read": (OPENED["publication.read"], "report"),
    "document.received": ("Ανέβασμα", "file"),
    "publication.published": ("Δημοσίευση", "report"),
    "publication.withdrawn": ("Απόσυρση", "report"),
    "message.created": ("Μήνυμα", "message"),
    "draft.sent": (
        "Μήνυμα",
        "reply",
    ),  # an automatic reply; one the office sent by hand is its own message.created
    "voice_reply.sent": ("Ηχητική απάντηση", "message"),
    "approval.approved": ("Έγκριση", "approval"),
    "approval.rejected": ("Απόρριψη έγκρισης", "approval"),
    "decision.confirmed": ("Επιβεβαίωση απόφασης", "decision"),
    "obligation.submit": ("Δήλωση πληρωμής", "deadline"),  # «Αποστολή στοιχείων» for a deadline (_deadlines)
    "obligation.complete": ("Επαλήθευση από το γραφείο", "deadline"),
    "obligation.reopen": ("Χρειάζονται ακόμη στοιχεία", "deadline"),  # «Νέο αίτημα πληρωμής» for a payment
    "obligation.proof": ("Αίτημα αποδεικτικού πληρωμής", "deadline"),
    "obligation.evidence": ("Αποστολή αποδεικτικού πληρωμής", "deadline"),
    "obligation.cancel": ("Ακύρωση από το γραφείο", "deadline"),
    "terms.accepted": ("Αποδοχή όρων χρήσης", None),
    "api.messages_read": ("Ανάγνωση μηνυμάτων μέσω API", None),
    "api.files_listed": ("Λίστα αρχείων μέσω API", None),
    "api.activity_read": ("Ανάγνωση δραστηριότητας μέσω API", None),
    "api.security_read": ("Ανάγνωση αλλαγών ασφαλείας μέσω API", None),
    "activity.exported": ("Εξαγωγή δραστηριότητας", None),
    **SECURITY,
}
# What a line without a subject is about, and the right it needs, if any.
ABOUT = {
    "terms.accepted": "Όροι χρήσης",
    "security.changed": "Ρυθμίσεις ασφαλείας",
    "api.messages_read": "Μηνύματα",
    "api.files_listed": "Αρχεία",
}
NEEDS = {"api.messages_read": "messages"}
# Who did it, where nobody did: the AI, as the client's messages page names it.
WHO = {"draft.sent": "Αυτόματη απάντηση από AI", "voice_reply.sent": "Φωνή από AI"}


def period(since=None, until=None, now=None):
    """(since, until) of ?since=&until=: each a day (2026-07-01, Greek time: from its start, until its end) or a moment
    with its time zone. By default until now and the 90 days before; at most a year: from a day to the same day a year
    later, both whole, counted in days, so neither a leap day nor a change of the clocks shortens it."""
    try:
        end = _moment(until, end=True) if until else now or timezone.now()
        start = _moment(since) if since else end - timedelta(days=DEFAULT_DAYS)
        if start >= end:
            raise DomainError("invalid_period", PERIOD_HELP)
        first, last = days(start, end)
    except OverflowError:  # past the calendar's ends (9999-12-31, or 0001-01-01 and the 90 days before)
        raise DomainError("invalid_period", PERIOD_HELP) from None
    try:
        too_long = last > _a_year_after(first)
    except ValueError:  # a year after 9999: past the calendar's end too
        raise DomainError("invalid_period", PERIOD_HELP) from None
    if too_long:
        raise DomainError("period_too_long", TOO_LONG)
    return start, end


def _a_year_after(day):
    try:
        return day.replace(year=day.year + 1)
    except ValueError:  # 29 February: the year after ends its February on the 28th
        return day.replace(year=day.year + 1, day=28)


def day(value):
    """A day as the form sends it (2026-07-01), or None."""
    try:
        return parse_date(value or "")
    except ValueError:  # well formed, but no such day (2026-02-30)
        return None


def _moment(value, end=False):
    try:
        day = parse_date(value)
        moment = None if day else parse_datetime(value)
    except ValueError:  # well formed, but no such day (2026-02-30)
        day = moment = None
    if day:
        return timezone.make_aware(datetime.combine(day + timedelta(days=1 if end else 0), time()))
    if moment is None or timezone.is_naive(moment):
        raise DomainError("invalid_period", PERIOD_HELP)
    return moment


def days(since, until):
    """The period as people read it: its first and its last day, Greek time."""
    return timezone.localtime(since).date(), timezone.localtime(until - timedelta(microseconds=1)).date()


def cursor(value):
    """?before=<next>: the sequence of the last event of the previous page."""
    if not value:
        return None
    if not value.isdigit() or len(value) > 18:
        raise DomainError("invalid_cursor", status=400)
    return int(value)


def events(since, until, before=None, limit=None, security=False):
    """Inside the client's space, with no lock (the chain is only read): up to `limit` events of the period (PAGE),
    newest first, older than the sequence `before`, and the cursor to the older ones (None at the end). The chain is
    looked at STEP rows at a time, and the walk ends where the period starts: record() stamps each time under the
    chain's lock, so a later sequence never holds an earlier time, and the last page of a period, or a security poll
    that finds little, never reads the client's whole history."""
    limit = limit or PAGE
    # A cursor past the chain's end starts at its end: the walk down from 10**18 to the newest event was some 5 *
    # 10**14 empty queries for one accepted request.
    head = (AuditEvent.objects.order_by("-sequence").values_list("sequence", flat=True).first() or 0) + 1
    before = head if before is None else min(before, head)
    found = []
    while before > 1:
        floor = max(1, before - STEP)
        rows = (
            AuditEvent.objects.filter(
                sequence__gte=floor, sequence__lt=before, event__in=SECURITY if security else ACTIONS
            )
            .select_related("actor")
            .order_by("-sequence")
        )
        for event in rows.iterator(chunk_size=limit):
            moment = _at(event)
            if moment is None or moment >= until:
                continue
            if moment < since:
                return found, None
            found.append(event)
            if len(found) == limit:
                return found, event.sequence
        edge = AuditEvent.objects.filter(sequence=floor).only("metadata").first()  # of any kind
        moment = _at(edge) if edge else None
        if moment and moment < since:
            return found, None
        before = floor
    return found, None


def lines(user, member, events):
    """The release gate, under the chain's lock: the lines this member of staff may see now among `events`. A ZIP of
    chosen files is a line for each file, so a page may hold fewer lines than events, or more."""
    from apps.businesses.models import Membership

    if member.role not in OFFICE:  # the office's administrators and its assistant read it, nobody else
        return []
    wanted = {}
    for event in events:
        kind = ACTIONS[event.event][1]
        if kind:
            wanted.setdefault(kind, set()).update(_objects(event))
    subjects = {kind: SUBJECTS[kind](user, member, _uuids(ids)) for kind, ids in wanted.items()}
    roles = dict(
        Membership.objects.filter(person_id__in={e.actor_id for e in events if e.actor_id}).values_list(
            "person_id", "role"
        )
    )
    found = []
    for event in events:
        label, kind = ACTIONS[event.event]
        for object_id in _objects(event):
            if kind:
                subject = subjects[kind].get(object_id)
            else:
                needed = NEEDS.get(event.event)
                subject = {"what": _about(event)} if not needed or needed in member.rights else None
            if subject is None:
                continue
            found.append(
                {
                    "at": _at(event),
                    "who": WHO.get(event.event) or who(event.actor, roles.get(event.actor_id)),
                    "event": event.event,
                    "action": subject.get("actions", {}).get(event.event, _label(event, label)),
                    "what": subject["what"] + _rights(event),
                    "device": subject.get("device", ""),
                }
            )
    return found


def _objects(event):
    """What one event is about: each file of a ZIP; nothing for a reply the office sent by hand (message.created
    tells it)."""
    data = event.metadata or {}
    if event.event == "bank_pack.downloaded":
        return [str(i) for i in data.get("ids", [])] if isinstance(data.get("ids"), list) else []
    if event.event == "draft.sent" and data.get("automatic") is not True:
        return []
    return [event.object_id]


def _label(event, label):
    """Removal or rights, and the office's access given or changed, where the event says which."""
    data = event.metadata or {}
    if event.event == "membership.updated" and "active" in data:
        return "Αλλαγή δικαιωμάτων" if data["active"] else "Αφαίρεση προσώπου"
    if event.event == "office.assigned" and "changed" in data:
        return "Αλλαγή δικαιωμάτων γραφείου" if data["changed"] else "Ανάθεση στο γραφείο"
    return label


def _rights(event):
    """The rights given, beside the person, as the «Πρόσβαση γραφείου» card and the people page name them."""
    from core.templatetags.labels import rights_label

    data = event.metadata or {}
    if (
        event.event not in {"membership.updated", "office.assigned"}
        or not isinstance(data.get("rights"), list)
        or data.get("active") is False
    ):
        return ""
    return " · " + (rights_label(data["rights"]) or "χωρίς δικαιώματα")


def who(person, role=None):
    """A person as the office reads them: «Βοηθός γραφείου» for the assistant, «Γραφείο · …» for the office's
    people."""
    if person is None:
        return "Σύστημα"
    if person.agent:
        from apps.businesses.assistant import ASSISTANT_NAME

        return ASSISTANT_NAME
    return ("Γραφείο · " if role in OFFICE else "") + person.email


def _about(event):
    data = event.metadata or {}
    if "since" in data and "until" in data:  # an export or an API read names its period
        try:
            first, last = days(parse_datetime(data["since"]), parse_datetime(data["until"]))
            return f"Περίοδος {first:%d/%m/%Y} – {last:%d/%m/%Y}"
        except (TypeError, ValueError):
            return "Περίοδος"
    if "count" in data:
        return f"{ABOUT[event.event]}: {data['count']}"
    return ABOUT.get(event.event, "")


def _uuids(values):
    found = set()
    for value in values:
        try:
            found.add(uuid.UUID(str(value)))
        except ValueError:
            pass
    return found


# What each event is about, for many at once: {object id: {"what", "device"?, "actions"?}} of those the reader may see;
# "actions": {event: what it is called} where the subject names it better than ACTIONS.


def _files(user, member, ids):
    """accessible_document's rule for a member of staff, for many files at once: the file's right, a message it was
    sent in that they may read, and for a narration or a video the report it speaks. A file withdrawn since is named by
    its kind; one whose 30 days passed keeps its name (its tombstone does). Named as the folders name it (folder_title:
    a report's file by the report's title), so a download and a reading of one report read alike."""
    from apps.documents.models import Document
    from apps.documents.services import folder_title
    from apps.publishing.models import Version
    from apps.publishing.services import media_reports
    from apps.messaging.models import Message
    from apps.messaging.services import is_visible
    from apps.publishing.services import media_refused

    found = list(Document.objects.filter(id__in=ids, right__in=member.rights).defer("text_enc"))
    carried = {}
    for message in Message.objects.filter(document_id__in=[d.id for d in found]).defer("body_enc"):
        carried.setdefault(message.document_id, []).append(message)
    refused = media_refused(user, member, [d for d in found if d.source == "worker"])
    versions = {
        v.document_id: v
        for v in Version.objects.filter(document_id__in=[d.id for d in found])
        .order_by("number")
        .only("id", "document_id", "number", "title")
    }  # the newest carries the title
    media = media_reports(found)
    return {
        str(d.id): {
            "what": "Αρχείο που αποσύρθηκε"
            if d.withdrawn
            else folder_title(d, versions.get(d.id), media.get(d.id))
        }
        for d in found
        if d.id not in refused
        and (d.id not in carried or any(is_visible(member, user, m) for m in carried[d.id]))
    }


def _reports(user, member, ids):
    from apps.publishing.models import Version
    from apps.publishing.services import readable_versions

    versions = list(Version.objects.filter(id__in=ids).select_related("deliverable"))
    return {
        str(v.id): {"what": "Αναφορά που αποσύρθηκε" if v.status == "withdrawn" else v.display_title}
        for v in readable_versions(user, member, versions)
    }


def _messages(user, member, ids):
    from apps.messaging.models import Message
    from apps.messaging.services import is_visible

    if "messages" not in member.rights:
        return {}
    found = (
        Message.objects.filter(id__in=ids).select_related("document").defer("body_enc", "document__text_enc")
    )
    return {
        str(m.id): {"what": "Μήνυμα προς το γραφείο" if m.direction == "in" else "Μήνυμα του γραφείου"}
        for m in found
        if is_visible(member, user, m) and (not m.document_id or m.document.right in member.rights)
    }


def _replies(user, member, ids):
    """An automatic reply (draft.sent) by the reply it sent: the client's question it answers, and the reply's own
    audience, which is at least as narrow (messaging.services.send_draft)."""
    from apps.messaging.models import DraftReply, Message
    from apps.messaging.services import is_visible

    if "messages" not in member.rights:
        return {}
    asked = {}
    for question, draft in DraftReply.objects.filter(id__in=ids).values_list("message_id", "id"):
        asked.setdefault(question, []).append(str(draft))
    sent = Message.objects.filter(reply_to_id__in=asked, automatic=True, document__isnull=True).defer(
        "body_enc"
    )
    return {
        draft: {"what": "Μήνυμα του γραφείου"}
        for m in sent
        if is_visible(member, user, m)
        for draft in asked[m.reply_to_id]
    }


def _approvals(user, member, ids):
    """Those the office follows, as its pages list them: an approval the client's people asked of each other stays
    theirs, its decision, who made it and when included."""
    from apps.approvals.services import followed_approvals, visible_approvals

    if "approvals" not in member.rights:
        return {}
    return {
        str(a.id): {"what": "Αίτημα έγκρισης"}
        for a in visible_approvals(user, followed_approvals(user, member).filter(id__in=ids))
    }


def _decisions(user, member, ids):
    from apps.decisions.models import Decision

    if "decisions" not in member.rights:
        return {}
    return {
        str(i): {"what": "Απόφαση"} for i in Decision.objects.filter(id__in=ids).values_list("id", flat=True)
    }


def _deadlines(user, member, ids):
    from apps.obligations.models import Obligation
    from apps.obligations.services import PAYMENTS, visible

    found = {}
    for item in visible(member.rights, Obligation.objects.filter(id__in=ids)).only("id", "category", "right"):
        if item.category in PAYMENTS:
            found[str(item.id)] = {
                "what": "Πληρωμή · " + PAYMENTS[item.category][0],
                "actions": {"obligation.reopen": "Νέο αίτημα πληρωμής"},
            }
        else:
            found[str(item.id)] = {
                "what": "Προθεσμία",
                "actions": {"obligation.submit": "Αποστολή στοιχείων"},
            }
    return found


def _members(user, member, ids):
    from apps.businesses.models import Membership

    if "people" not in member.rights:
        return {}
    return {
        str(m.id): {"what": who(m.person, m.role)}
        for m in Membership.objects.filter(id__in=ids).select_related("person")
    }


def _links(user, member, ids):
    from apps.accounts.models import Invitation
    from core.tenancy import current_scope

    if "people" not in member.rights:
        return {}
    links = Invitation.objects.filter(id__in=ids, business_id=current_scope().business_id).select_related(
        "person"
    )
    return {
        str(link.id): {"what": who(link.person, link.role)} for link in links
    }  # not row-secured: the filter above


def _devices(user, member, ids):
    """A device by its name, and whose it is. Only devices that acted here: their ids come from this client's chain."""
    from apps.accounts.models import Device
    from apps.businesses.models import Membership

    if "people" not in member.rights:
        return {}
    rows = {str(d.id): d for d in Device.objects.filter(id__in=ids).select_related("person")}
    roles = dict(
        Membership.objects.filter(person_id__in={d.person_id for d in rows.values()}).values_list(
            "person_id", "role"
        )
    )
    return {
        key: {"what": who(device.person, roles.get(device.person_id)), "device": device.label}
        for key, device in rows.items()
    }


SUBJECTS = {
    "file": _files,
    "report": _reports,
    "message": _messages,
    "reply": _replies,
    "approval": _approvals,
    "decision": _decisions,
    "deadline": _deadlines,
    "member": _members,
    "link": _links,
    "device": _devices,
    "access": lambda user, member, ids: {},
}  # per-business device access, gone 2026


def csv_rows(lines, header=False):
    """Lines as CSV for Excel: `;` between fields, the time in Greek, and every cell plain text."""
    out = io.StringIO()
    writer = csv.writer(out, delimiter=";", lineterminator="\r\n")
    if header:
        writer.writerow(HEADERS)
    for line in lines:
        writer.writerow(
            [
                timezone.localtime(line["at"]).strftime("%d/%m/%Y %H:%M:%S") if line["at"] else "",
                *(_cell(line[name]) for name in ("who", "action", "what", "device")),
            ]
        )
    return out.getvalue()


# What makes a spreadsheet read a cell as a formula, the full-width forms some locales accept included (OWASP, CSV
# injection), and what may stand before it unseen.
FORMULA = ("=", "+", "-", "@", "＝", "＋", "－", "＠")
UNSEEN = " \t\r\n\x0b\x0c"


def _cell(value):
    """A file or a device a client named so that a spreadsheet would run it (= + - @, their full-width forms, or any of
    them after spaces, tabs or line breaks) is marked as text with a leading apostrophe and shown as written, never
    run; so is one that starts with a tab or a line break."""
    if value and (value[0] in "\t\r\n" or value.lstrip(UNSEEN)[:1] in FORMULA):
        return "'" + value
    return value
