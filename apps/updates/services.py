from django.utils import timezone
from core.runtime import encrypt_text
from core.errors import DomainError
from core.validation import audience_match, deep_link, kad_codes, text
from core.tenancy import current_scope
from apps.businesses.models import Business
from apps.audit.services import record
from apps.notifications.services import notify_owners
from .models import UpdateItem


def _deadline(value):
    """The deadline from the office form: a date-time, or a bare date whose day Athens midnight closes."""
    from datetime import datetime, time, timedelta
    from zoneinfo import ZoneInfo
    from django.utils.dateparse import parse_date, parse_datetime

    if not value:
        return None
    raw = str(value).strip()
    day = parse_date(raw) if len(raw) == 10 else None
    if day:
        return datetime.combine(day + timedelta(days=1), time.min, ZoneInfo("Europe/Athens"))
    moment = parse_datetime(raw)
    if not moment:
        raise DomainError("invalid_expires_at")
    return moment if moment.tzinfo else moment.replace(tzinfo=ZoneInfo("Europe/Athens"))


def create_item(actor, data, sent=("", "")):
    """`sent`: the form's send key and digest (core/sending.py), kept with the update it makes."""
    from core.policy import membership_for

    membership_for(actor, "updates", office=True)  # what one may not read, one does not write
    from apps.ai_jobs.services import enqueue, wanted

    wanted("match_update")  # an update reaches the client only through its match: off, it would wait for ever
    if data.get("kind") not in {"news", "funding"}:
        raise DomainError("invalid_update_kind")
    business = Business.objects.get(id=current_scope().business_id)
    # Matched on KAD codes alone: an update for no code reached nobody, and one the match could not read failed it.
    item = UpdateItem(
        title=text(data["title"], 220),
        kind=data["kind"],
        source_url=text(data.get("source_url", ""), 500),
        kads=kad_codes(data.get("kads", [])),
        expires_at=_deadline(data.get("expires_at")),
        send_key=sent[0],
        send_digest=sent[1],
    )
    if not item.kads:
        raise DomainError("kads_required", "Γράψτε τους ΚΑΔ που αφορά η ενημέρωση.")
    if item.kind == "funding" and not item.expires_at:
        raise DomainError("funding_needs_deadline", "Βάλτε την προθεσμία του προγράμματος.")
    if item.expires_at and item.expires_at <= timezone.now():
        raise DomainError("update_already_expired", "Η προθεσμία έχει ήδη περάσει.")
    body = text(
        data["body"], 10000, "body_too_long"
    )  # the client reads it and the match checks it, whole or not at all
    item.business_id = business.id
    item.body_enc = encrypt_text(body, "update", business.id, item.id)
    item.save()
    enqueue(
        "match_update",
        "update",
        item.id,
        {
            "title": item.title,
            "body": body,
            "business": {"kads": business.kads},
            "criteria": {"kads": item.kads},
        },
    )
    return item


def apply_match(item_id, result):
    item = UpdateItem.objects.select_for_update().get(id=item_id)
    business = Business.objects.get(id=item.business_id)
    match = audience_match(business.kads, item.kads)
    if item.status != "review":
        raise DomainError("update_already_processed", status=409)
    if item.expires_at and item.expires_at <= timezone.now():
        # The check came back after the deadline: telling the client now would only waste their time.
        item.status = "expired"
        item.save()
        record("update.checked", item.id, metadata={"status": "expired"}, actor_kind="worker")
        return item
    if match and result.get("approved") is True and result.get("relevant") is True and result.get("reason"):
        item.status = "published"
        item.match_reason_enc = encrypt_text(
            str(result["reason"])[:4000], "update-reason", item.business_id, item.id
        )
        notify_owners(
            f"update:{item.id}",
            "Διαβάστε τη νέα ενημέρωση που αφορά τη δραστηριότητά σας.",
            deep_link(item.business_id, f"updates/#update-{item.id}"),
            "updates",
        )
    else:
        item.status = "not_matched" if not match else "exception"
    item.save()
    record("update.checked", item.id, metadata={"status": item.status}, actor_kind="worker")
    return item
