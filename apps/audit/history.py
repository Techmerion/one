"""Access history for the business owner: who opened which document or report,
and when. It is read from the audit chain, and each line obeys the reader's current rights (RIGHTS-01): an event
about a file the owner may not open now is left out, title and all."""

from django.core.exceptions import ValidationError
from django.http import Http404
from core.errors import DomainError
from core.policy import OFFICE
from .models import AuditEvent

# A ZIP of the bank folder is one event that names its files (documents.bank_pack_release): a download of each, as
# the count of unopened files and the office's activity export read it. It was missing here, so thirty files taken
# at once left no line where the owner is told to look for access they do not know.
OPENED = {
    "document.view": "Άνοιγμα",
    "document.download": "Λήψη",
    "publication.read": "Ανάγνωση",
    "bank_pack.downloaded": "Λήψη (ZIP)",
}
SCAN = 200  # recent events looked at; enough for a small business, and bounded for a large one


def access_history(user, membership, limit=30):
    from apps.businesses.models import Membership
    from apps.documents.services import accessible_document
    from apps.publishing.models import Version

    events = list(
        AuditEvent.objects.filter(event__in=OPENED).select_related("actor").order_by("-sequence")[:SCAN]
    )
    roles = dict(
        Membership.objects.filter(person_id__in={e.actor_id for e in events if e.actor_id}).values_list(
            "person_id", "role"
        )
    )
    names = {}
    lines = []
    for event in events:
        who = event.actor.email if event.actor else "Σύστημα"
        if roles.get(event.actor_id) in OFFICE:
            who = "Γραφείο · " + who
        for object_id in _objects(event):
            if object_id not in names:
                names[object_id] = _title(
                    user, membership, event.event, object_id, accessible_document, Version
                )
            title = names[object_id]
            if title is None:
                continue
            lines.append({"at": _at(event), "who": who, "what": title, "action": OPENED[event.event]})
            if len(lines) == limit:
                return lines
    return lines


def _objects(event):
    """The files or the report an event is about: its object, or each file of a ZIP."""
    if event.event != "bank_pack.downloaded":
        return [event.object_id]
    ids = (event.metadata or {}).get("ids")
    return [str(i) for i in ids] if isinstance(ids, list) else []


def _at(event):
    """The time the chain vouches for (AUDIT-03): `created_at` is outside the hashed fields."""
    from django.utils.dateparse import parse_datetime

    try:
        return parse_datetime(str((event.metadata or {}).get("at", "")))
    except ValueError:
        return None


def _title(user, membership, kind, object_id, accessible_document, Version):
    if kind == "publication.read":
        from apps.publishing.services import readable_versions

        version = (
            Version.objects.select_related("deliverable")
            .filter(id=object_id, status__in=["published", "superseded"])
            .first()
        )
        return version.title if version and readable_versions(user, membership, [version]) else None
    try:
        return accessible_document(user, object_id, clean=False, purged_ok=True).name
    except (Http404, DomainError, ValidationError, ValueError):
        return None
