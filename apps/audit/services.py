from django.utils import timezone
from apps.businesses.models import Business
from core.crypto import canonical, digest
from core.tenancy import current_scope
from .models import AuditEvent


def lock_audit_chain():
    """Lock order rule: a transaction that will both lock other rows and write audit takes this lock FIRST.
    record() takes it anyway, so taking it up front keeps every such path in one order (no deadlocks).
    NO KEY UPDATE still serialises audit writers, but unlike FOR UPDATE it does not block the KEY SHARE locks
    that every insert into a tenant table takes on its business row for the foreign-key check."""
    Business.objects.select_for_update(no_key=True).get(id=current_scope().business_id)


def record(event, object_id, actor=None, metadata=None, actor_kind="person"):
    lock_audit_chain()
    last = AuditEvent.objects.order_by("-sequence").first()
    from core.audit_context import metadata as request_metadata

    data = {
        "event": event,
        "object_id": str(object_id),
        "actor": actor.pk if actor else None,
        "actor_kind": actor_kind,
        "sequence": last.sequence + 1 if last else 1,
        "previous_hash": last.entry_hash if last else "0" * 64,
        "metadata": {"at": timezone.now().isoformat(), **request_metadata(), **(metadata or {})},
    }
    return AuditEvent.objects.create(
        actor=actor,
        actor_kind=actor_kind,
        event=event,
        object_id=str(object_id),
        sequence=data["sequence"],
        previous_hash=data["previous_hash"],
        metadata=data["metadata"],
        entry_hash=digest(canonical(data)),
    )


def verify_chain():
    previous = "0" * 64
    sequence = 0
    for event in AuditEvent.objects.order_by("sequence").iterator(chunk_size=2000):  # streamed, not cached
        sequence += 1
        data = {
            "event": event.event,
            "object_id": event.object_id,
            "actor": event.actor_id,
            "actor_kind": event.actor_kind,
            "sequence": event.sequence,
            "previous_hash": event.previous_hash,
            "metadata": event.metadata,
        }
        if (
            event.sequence != sequence
            or event.previous_hash != previous
            or digest(canonical(data)) != event.entry_hash
        ):
            return {"valid": False, "checked": sequence}
        previous = event.entry_hash
    return {"valid": True, "checked": sequence, "head": previous}
