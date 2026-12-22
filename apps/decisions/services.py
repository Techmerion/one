from django.utils import timezone
from core.policy import OFFICE, membership_for
from core.errors import DomainError
from apps.audit.services import record
from .models import Decision


def confirm(actor, decision_id, version):
    # «Συμφωνώ» is the client's word. Office staff with the decisions right record proposals; they never agree for
    # the client, or the client's own confirmation is used up.
    if membership_for(actor, "decisions").role in OFFICE:
        raise DomainError("decision_client_only", "Τη συμφωνία τη δίνει ο πελάτης.", 403)
    item = Decision.objects.select_for_update().get(id=decision_id)
    if item.version != version or item.confirmed_at:
        raise DomainError("decision_conflict", status=409)
    item.confirmed_by = actor
    item.confirmed_at = timezone.now()
    item.save(update_fields=["confirmed_by", "confirmed_at", "updated_at"])
    record("decision.confirmed", item.id, actor, {"version": version})
    return item
