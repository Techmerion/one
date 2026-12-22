"""Unopened files: the office's files still on the server in
a client's «Από το γραφείο» and bank folder that nobody at the client has opened, read or downloaded yet.

Read from the client's own audit trail: a file is opened once one of the client's people (never the office, never its
assistant) viewed or downloaded it, read its report's page, or took it in a ZIP of its folder. The office's start page
counts them (core/digest.py); the client's office page and the office API list them, soonest to leave first. Nothing
is sent to the client: the office decides whether to call."""

from datetime import timedelta
from types import SimpleNamespace
from django.utils import timezone

# A client opening a file, as the audit trail names it (apps/audit/history.py), and a ZIP of a folder («Λήψη όλων»).
OPENED = ("document.view", "document.download", "publication.read")
PACKED = "bank_pack.downloaded"
EVENTS = (*OPENED, PACKED)  # the events of the audit trail's index for this (apps/audit/models.py)
MOST = 100  # files one list gives: the client's office page and the office API
# Days left at which a file nobody opened needs the office: the lists
# highlight it, and its client needs attention on the start page, in the office API and in the connector.
LEAVING_SOON = 5


def leaving_soon(days):
    """Whether a file nobody opened, `days` from leaving the server (None: there is none), needs the office now."""
    return days is not None and days <= LEAVING_SOON


def _people():
    """The client's people, past ones included, as a subquery: whoever holds an office membership here never counts."""
    from apps.businesses.models import Membership
    from core.policy import OFFICE

    return Membership.objects.exclude(
        person_id__in=Membership.objects.filter(role__in=OFFICE).values("person_id")
    ).values("person_id")


def files():
    """Inside a client's tenant context: its office files still on the server that nobody at the client opened, soonest
    to leave first, each with its title as the folders show it, its shelf and period, when its 30 days began and end,
    and `needs`: the sets of rights that each open it for a member of staff (shown). A handful of queries, whatever the
    size of the audit trail (its index on these events)."""
    from apps.audit.models import AuditEvent
    from apps.publishing.models import Version
    from apps.publishing.services import media_reports
    from .models import Document
    from .services import FOLDER_DAYS, available_until, corrected_since, folder_title, shelf, shelf_filter

    docs = list(
        Document.objects.filter(
            shelf_filter("folder") | shelf_filter("bank"), withdrawn=False, purged_at__isnull=True
        )
        .exclude(corrected_since())
        .defer("text_enc")
    )
    if not docs:
        return []
    carriers = list(
        Version.objects.filter(document_id__in=[d.id for d in docs])
        .order_by("number")
        .only("id", "document_id", "number", "title")
    )
    versions = {v.document_id: v for v in carriers}  # the newest carries the title, as in the folders
    clients = _people()
    named = {str(d.id): d.id for d in docs}
    named.update({str(v.id): v.document_id for v in carriers})  # a report's page read is its file read
    seen = {
        named[object_id]
        for object_id in AuditEvent.objects.filter(
            event__in=OPENED, object_id__in=list(named), actor_id__in=clients
        ).values_list("object_id", flat=True)
    }
    for packed in AuditEvent.objects.filter(
        event=PACKED, actor_id__in=clients, created_at__gte=min(d.created_at for d in docs)
    ).values_list("metadata", flat=True):
        seen.update(named[str(i)] for i in (packed or {}).get("ids", []) if str(i) in named)
    waiting = [d for d in docs if d.id not in seen]
    media = media_reports(waiting)
    needs = _needs(waiting, media)
    found = []
    for d in waiting:
        until = available_until(d)
        found.append(
            SimpleNamespace(
                id=d.id,
                title=folder_title(d, versions.get(d.id), media.get(d.id)),
                shelf=shelf(d),
                period=d.period,
                mime=d.mime,
                published_at=until - timedelta(days=FOLDER_DAYS),
                until=until,
                needs=needs[d.id],
            )
        )
    return sorted(found, key=lambda item: (item.until, item.title, str(item.id)))


def _needs(docs, media):
    """{document id: the sets of rights that each open it}, by the folders' rules for a member of staff
    (documents.visible_documents): the file's own right; a file sent in messages is as private as one of them; a
    report's video as private as its report (publishing.media_refused)."""
    from apps.messaging.models import Message

    carried = {}
    for document_id, audience in Message.objects.filter(
        document_id__in={d.id for d in docs} | {v.document_id for v in media.values()}
    ).values_list("document_id", "audience_rights"):
        carried.setdefault(document_id, []).append(frozenset(audience))

    def through(document_id, rights):
        return [rights | audience for audience in carried.get(document_id, [frozenset()])]

    result = {}
    for d in docs:
        alternatives, report = through(d.id, frozenset({d.right})), media.get(d.id)
        if report is None:
            result[d.id] = alternatives
            continue
        readable = (
            through(report.document_id, frozenset({"reports", report.deliverable.right}))
            if report.status in ("published", "superseded")
            else []
        )
        result[d.id] = [one | other for one in alternatives for other in readable]
    return result


def shown(items, rights):
    """Those of `items` (files()) a member of staff with these rights opens."""
    rights = set(rights)
    return [item for item in items if any(needed <= rights for needed in item.needs)]


def listed(member):
    """Inside a client's tenant context: the unopened files this member of staff opens, soonest to leave first, each
    with its days left and whether that is soon; at most MOST of them, and how many in all."""
    from .services import days_left, left_label

    items = shown(files(), member.rights)
    today = timezone.localdate()
    for item in items[:MOST]:
        item.days_left = days_left(item.until, today)
        item.left_label = left_label(item.days_left)
        item.soon = leaving_soon(item.days_left)
    return items[:MOST], len(items)


def opened(member, documents):
    """After one of the client's people opened, read or downloaded `documents` (core/views.py, the event recorded): the
    office's numbers for the client counted again at once when that was the first opening by the client's people of
    an office file still on the server. A later opening changes no number, and neither do the office's own."""
    from core.policy import OFFICE
    from .services import shelf

    if member.role in OFFICE or not any(
        shelf(d) in ("folder", "bank") and not d.purged_at and _first(d) for d in documents
    ):
        return
    from core.digest import refresh_after_change

    refresh_after_change()


def _first(document):
    """Whether the opening just recorded is the only one of this file, or of a version page that carries it, by the
    client's people: the pages, then one look on the audit trail's index for these events, two rows at most. (A file
    taken in a ZIP first is counted once more on its first opening alone.)"""
    from apps.audit.models import AuditEvent
    from apps.publishing.models import Version

    ids = [
        str(document.id),
        *map(str, Version.objects.filter(document_id=document.id).values_list("id", flat=True)),
    ]
    return (
        len(
            AuditEvent.objects.filter(
                event__in=OPENED, object_id__in=ids, actor_id__in=_people()
            ).values_list("id", flat=True)[:2]
        )
        < 2
    )
