import json
import re
import secrets
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo
from django.conf import settings
from django.db.models import Case, F, Q, Value, When
from django.utils import timezone
from core.crypto import token_digest
from core.runtime import encrypt_text, decrypt_text
from core.tenancy import current_scope, tenant_context
from core.state import DELIVERY_STATUSES, next_allowed, delivery_transition
from core.errors import DomainError
from apps.businesses.models import BusinessSettings, Membership
from apps.accounts.models import ChannelBinding
from apps.audit.services import lock_audit_chain, record
from .models import Notification, NotificationAttempt
from . import channels as providers

ENABLED_CHANNELS = {"inapp", "email", "push"}
BUSINESS_CHANNELS = {
    "inapp",
    "email",
}  # push is each person's own choice, on a live device of theirs


def notify(person, event_key, action_text, path, channels=None, obligation=None):
    if (
        not action_text
        or len(action_text) > 1000
        or not path.startswith(f"/b/{current_scope().business_id}/")
    ):
        raise DomainError("invalid_notification")
    if person.agent:
        return []  # the office's assistant reads what waits through its key; nobody would read its notices
    flags, _ = BusinessSettings.objects.get_or_create()
    # A business saved before v2 may still list SMS or Viber: stored routes that no longer exist are skipped.
    chosen = list(
        channels
        if channels is not None
        else ([c for c in flags.channels if c in BUSINESS_CHANNELS] or ["inapp", "email"])
    )
    if channels is None:
        chosen.append("push")  # the person's own choice on their own device: no business switch
    if not set(chosen) <= ENABLED_CHANNELS:
        raise DomainError("invalid_channel")
    if "email" in chosen and providers.never_mailed(person.email):
        # A reserved test address has no mailbox: an email notice could only be refused, and each refusal asked the
        # office for a decision it cannot make. Such a person is told in the app, also where the business chose email
        # alone: otherwise nothing at all would tell them.
        chosen = ["inapp"] + [c for c in chosen if c not in ("email", "inapp")]
    created = []
    for channel in dict.fromkeys(chosen):
        targets = [None]
        if channel == "push":
            targets = list(
                ChannelBinding.objects.filter(
                    person=person,
                    business_id=current_scope().business_id,
                    revoked_at__isnull=True,
                    channel="webpush",
                ).filter(device__revoked_at__isnull=True)
            )
            if not targets:
                continue  # nothing registered on a live device: push would only fail and look like an outage
        for target in targets:
            actual_channel = target.channel if target else channel
            key = event_key + (":" + str(target.id) if target else "")
            item, new = Notification.objects.get_or_create(
                recipient=person,
                event_key=key,
                channel=actual_channel,
                defaults={
                    "action_text": action_text,
                    "path": path,
                    "available_at": next_allowed(timezone.now(), flags.quiet_start, flags.quiet_end),
                    "obligation": obligation,
                    "obligation_revision": obligation.revision if obligation else 0,
                },
            )
            if new and target:
                payload = {"binding_id": str(target.id)}
                item.delivery_payload_enc = encrypt_text(
                    json.dumps(payload), "notification", item.business_id, item.id
                )
                item.save(update_fields=["delivery_payload_enc"])
            if new:
                created.append(item)
    return created


def notify_owners(event_key, action_text, path, *rights, obligation=None):
    """The owner and representatives, each only with all the `rights` that opening the notice's page takes: one
    without tasks was told of obligations, one without decisions of every proposal, daily, and one without
    payroll of each payroll report. News goes only to those who did not switch it off. Returns how many were
    given a new notice."""
    members = Membership.objects.filter(active=True, role__in=["owner", "representative"]).select_related(
        "person"
    )
    if "updates" in rights:
        members = members.filter(updates_opt_out=False)
    told = 0
    for member in members:
        if set(rights) <= set(member.rights):
            told += bool(notify(member.person, event_key, action_text, path, obligation=obligation))
    return told


def current_office_member(member):
    """An office membership counts only while the person is active staff of this business's firm (as in
    core/policy.py): a deactivated staff member gets no new office notifications and none still queued."""
    from core.policy import office_capability, OFFICE
    from apps.businesses.models import Business

    if member.role not in OFFICE:
        return True
    firm_id = Business.objects.filter(id=member.business_id).values_list("firm_id", flat=True).first()
    return bool(firm_id) and office_capability(member.person, firm_id, admin=member.role == "admin")


def notify_office(event_key, action_text, path, opens, obligation=None):
    """The office members `opens(member)` lets open what `path` leads to, by that page's own rule. How
    many were told, so a page says the office was told only when someone was."""
    told = 0
    for member in Membership.objects.filter(active=True, role__in=["staff", "admin"]).select_related(
        "person"
    ):
        if current_office_member(member) and opens(member):
            # Push only where the person switched it on, on a live device of theirs.
            notify(
                member.person,
                event_key,
                action_text,
                path,
                channels=["inapp", "email", "push"],
                obligation=obligation,
            )
            told += not member.person.agent  # the assistant reads no notices (notify): it told nobody
    return told


def destination_for(item):
    payload = json.loads(
        decrypt_text(item.delivery_payload_enc, "notification", item.business_id, item.id) or "{}"
    )
    if item.channel == "inapp":
        return "", item.action_text, item.path
    if item.channel == "email":
        return item.recipient.email, item.action_text, item.path
    query = ChannelBinding.objects.filter(
        person=item.recipient, business_id=item.business_id, channel=item.channel, revoked_at__isnull=True
    )
    if payload.get("binding_id"):
        query = query.filter(id=payload["binding_id"], device__revoked_at__isnull=True)
    binding = query.first()
    if not binding:
        raise providers.Unconfigured("no_channel_binding")
    item.used_binding_id = binding.id  # an expired push destination revokes exactly this binding
    address = decrypt_text(binding.address_enc, "channel", binding.business_id, binding.id)
    return json.loads(address) if item.channel == "webpush" else address, item.action_text, item.path


REMINDER_KEY = re.compile(r"^obligation:[0-9a-f-]{36}:r[0-9]+:d([0-9]+)(?::|$)")
CLIENT_DEADLINE_KEY = re.compile(
    r"^(obligation-created:|obligation:[0-9a-f-]{36}:r[0-9]+:(d[0-9]+|reopened)(?::|$))"
)


def valid_until(item, obligation=None):
    """When a deadline's notice to the client stops being true: the deadline, and for a reminder the end of its own
    day in Athens. None for every other notice. A push the provider keeps for a phone that is off goes no later."""
    if item.event_key.startswith(("request:", "request-created:")):
        from apps.obligations.document_requests import valid_until as asked_until

        return asked_until(item)  # documents the office asked for, by their own due date
    if not item.obligation_id or not CLIENT_DEADLINE_KEY.match(item.event_key):
        return None
    if obligation is None:
        from apps.obligations.models import Obligation

        obligation = Obligation.objects.get(id=item.obligation_id)
    until = obligation.due_at
    reminder = REMINDER_KEY.match(item.event_key)
    if reminder:
        athens = ZoneInfo("Europe/Athens")
        day = obligation.due_at.astimezone(athens).date() - timedelta(days=int(reminder[1]))
        until = min(until, datetime.combine(day + timedelta(days=1), time(), athens))
    return until


def should_cancel(item):
    if not item.recipient.is_active:
        return True
    member = Membership.objects.filter(person=item.recipient, active=True).select_related("person").first()
    if not member or not current_office_member(member):
        return True
    approval = re.match(r"^approval:([0-9a-f-]{36}):v([0-9]+):", item.event_key)
    if approval:
        from apps.approvals.models import Approval
        from apps.approvals.services import replaced

        waiting = Approval.objects.filter(
            id=approval[1], version=int(approval[2]), decision="pending", approver=item.recipient
        ).first()
        # Nor once its report was replaced, though the sweep has not ended it yet: the answer would be refused.
        return waiting is None or replaced(waiting)
    update = re.match(r"^update:([0-9a-f-]{36})(?::|$)", item.event_key)
    if update:
        # Checked again at send time: the programme may have closed, or the client switched news off,
        # while the notice waited for quiet hours or a provider outage.
        from apps.updates.models import UpdateItem

        if member.updates_opt_out:
            return True
        return (
            not UpdateItem.objects.filter(id=update[1], status="published")
            .filter(Q(expires_at__isnull=True) | Q(expires_at__gt=timezone.now()))
            .exists()
        )
    if item.event_key.startswith("security:") and item.path.endswith("/people/"):
        # The owner's notice of a change leads to «Άνθρωποι & συσκευές», still theirs to open when sent (security.py).
        return member.role != "owner" or "people" not in member.rights
    decision = re.match(r"^decision:([0-9a-f-]{36}):v([0-9]+):", item.event_key)
    if decision:
        from apps.decisions.models import Decision

        return not Decision.objects.filter(
            id=decision[1], version=int(decision[2]), confirmed_at__isnull=True
        ).exists()
    if item.event_key.startswith("request-answered:"):
        from apps.obligations.document_requests import answer_cancelled

        return answer_cancelled(item, member)  # a client's answer, to whoever asked: while it still stands
    asked = re.match(r"^request(?:-created)?:([0-9a-f-]{36})(?::|$)", item.event_key)
    if asked:
        from apps.obligations.document_requests import cancelled

        return cancelled(
            item, member, asked[1]
        )  # nothing to the client after its due date, as for a deadline
    if item.obligation_id:
        from apps.obligations.models import Obligation
        from apps.obligations.services import rights_of

        obligation = Obligation.objects.get(id=item.obligation_id)
        from core.policy import OFFICE

        if member.role not in OFFICE:
            if not rights_of(obligation) <= set(member.rights):
                return True
            # Nothing reaches the client after the deadline, its first notice and a reopening's included; the office is
            # told instead (tell_office_lapsed). A reminder's words count the days from the day it was made («Αύριο
            # λήγει»): one that waited (quiet hours, a provider outage) into a later day is not sent either; the next
            # reminder follows.
            until = valid_until(item, obligation)
            if until and timezone.now() >= until:
                return True
        if obligation.status == "cancelled":  # only its cancellation is still news
            # A push notice's key ends with its device (notify): the event is read without it, or the cancellation
            # reached the app and the email and never the phone.
            event = item.event_key.rsplit(":", 1)[0] if item.channel == "webpush" else item.event_key
            return not event.endswith(":cancelled") or obligation.revision != item.obligation_revision
        return (
            obligation.status in {"complete", "received"} or obligation.revision != item.obligation_revision
        )
    return False


def waiting_to_send(now):
    """Whether deliver_one would find a notice to send now: the sweep offers the courier a business only then (one job
    per business and pass was hundreds of jobs a minute for up to 500 clients)."""
    return (
        Notification.objects.filter(
            status__in=["queued", "failed"],
            lease_hash="",
            available_at__lte=now,
            attempt_count__lt=F("attempt_limit"),
        )
        .filter(Q(lease_until__isnull=True) | Q(lease_until__lte=now))
        .exists()
    )


def mark_ambiguous_sends(now):
    """A send whose lease expired without a recorded result may already have reached the person (the worker
    can die after the provider accepted it). It becomes "unknown", never retryable, until reconciled. A receipt
    that already confirmed delivery is final: only the lease is cleared then."""
    for item in (
        Notification.objects.select_for_update(skip_locked=True)
        .filter(lease_until__lte=now)
        .exclude(lease_hash="")
    ):
        NotificationAttempt.objects.filter(notification=item, finished_at__isnull=True).update(
            status="unknown", error_code="lease_expired", finished_at=now
        )
        item.status = delivery_transition(item.status, "unknown")
        item.lease_hash = ""
        item.lease_until = None
        item.save()


# Refusals with nothing left to act on: the destination is gone (a push subscription its service ended, a device's
# binding revoked, a route the app no longer has, an endpoint it never contacts) or mail stays local in development.
GONE = {
    "destination_expired",
    "no_channel_binding",
    "channel_unconfigured",
    "webpush_unconfigured_or_invalid",
    "email_not_configured",
}


def deliver_one(business_id, provider=None):
    raw_lease = secrets.token_urlsafe(32)
    with tenant_context(business_id):
        lock_audit_chain()  # lock order rule: audit chain first (see core/http.py)
        now = timezone.now()  # after the wait for the lock: quiet hours that began meanwhile count
        if BusinessSettings.objects.filter(read_only=True).exists():
            return False  # frozen: no send starts, even by a courier queued before; the queue waits
        # Resolve crashed sends first, so the claim below can never pick one up and send it again.
        mark_ambiguous_sends(now)
        item = (
            Notification.objects.select_for_update(skip_locked=True)
            .filter(
                status__in=["queued", "failed"],
                lease_hash="",
                available_at__lte=now,
                attempt_count__lt=F("attempt_limit"),
            )
            .filter(Q(lease_until__isnull=True) | Q(lease_until__lte=now))
            .order_by("created_at")
            .first()
        )
        if not item:
            return False
        if should_cancel(item):
            item.status = "cancelled"
            item.save(update_fields=["status"])
            return True
        flags = BusinessSettings.objects.first()
        later = next_allowed(now, flags.quiet_start, flags.quiet_end) if flags else now
        if later > now:
            # Quiet hours again at dispatch, without spending an attempt: one queued at 21:59 that the courier reached
            # at 22:01, or a retry whose backoff ended at night, waits for the morning.
            item.available_at = later
            item.save(update_fields=["available_at"])
            return True
        item.lease_hash = token_digest(settings.TOKEN_PEPPER, raw_lease, "notification-lease")
        item.lease_until = now + timedelta(minutes=2)
        item.attempt_count += 1
        item.save(update_fields=["lease_hash", "lease_until", "attempt_count"])
        attempt = NotificationAttempt.objects.create(
            notification=item, number=item.attempt_count, generation=item.generation
        )
        notification_id = str(item.id)
        attempt_id = attempt.id
        generation = item.generation
        try:
            destination, text, path = destination_for(item)
            preparation_error = None
        except providers.Unconfigured as e:
            preparation_error = e.code
            destination = text = path = ""
        channel = item.channel
        binding_id = getattr(item, "used_binding_id", None)
        expires = valid_until(item)
    # No database transaction is held during remote I/O.
    error = ""
    if preparation_error:
        result = providers.DeliveryResult("blocked")
        error = preparation_error
    else:
        try:
            result = (
                provider(channel, destination, text, path, notification_id)
                if provider
                else providers.send(channel, destination, text, path, notification_id, generation, expires)
            )
        except providers.Unconfigured as e:
            result = providers.DeliveryResult("blocked")
            error = e.code
        except Exception:
            # Adapters classify their own failures; anything escaping them may have happened after acceptance.
            result = providers.DeliveryResult("unknown")
            error = "provider_exception"
        error = error or result.error_code
    with tenant_context(business_id):
        lock_audit_chain()  # lock order rule: audit chain first (see core/http.py)
        item = Notification.objects.select_for_update().get(id=notification_id)
        attempt = NotificationAttempt.objects.get(id=attempt_id)
        # The provider's id for this send (a Message-ID, a push location) is kept as evidence whatever happens to the
        # lease; a late answer without one never erases it.
        attempt.provider_id = result.provider_id or attempt.provider_id
        if item.lease_hash != token_digest(settings.TOKEN_PEPPER, raw_lease, "notification-lease"):
            # The lease expired (the sweep marked this send "unknown") or was replaced. The late answer is kept as
            # evidence on this attempt only.
            attempt.error_code = (error or result.status) + ":after_lease"
            if result.status == "sent" and attempt.status not in {"delivered", "opened"}:
                attempt.status = "sent"
            attempt.save()
            return True
        attempt.status = result.status
        attempt.error_code = error
        attempt.finished_at = timezone.now()
        attempt.save()
        if item.status != "cancelled":
            item.status = delivery_transition(item.status, result.status)
        if error == "expired_before_send":  # its time passed while connecting: no longer true, never sent
            item.status = "cancelled"
        if item.status == "failed" and item.attempt_count >= item.attempt_limit:
            # Every try was refused: a person decides, as for one the provider could not deliver (resend or abandon).
            # Left "failed", nobody was told and nothing tried again.
            item.status = "undelivered"
        if item.status == "blocked" and error not in GONE:
            # Refused for good for a reason a person can act on (an address the mail server refuses): the same wait for
            # their resend or abandon. Left "blocked", nobody was told and the event never made another.
            item.status = "undelivered"
        if error == "destination_expired" and binding_id:
            # The push service says this subscription/token no longer exists: stop using it.
            ChannelBinding.objects.filter(id=binding_id, revoked_at__isnull=True).update(
                revoked_at=timezone.now()
            )
        item.lease_until = None
        item.lease_hash = ""
        item.available_at = timezone.now() + timedelta(
            seconds=backoff(item.attempt_count, result.retry_after)
        )
        item.save()
        record("notification.attempt", item.id, metadata={"channel": item.channel, "status": result.status})
    return True


def backoff(attempt_count, retry_after=0):
    """Exponential with jitter (so many businesses do not retry in step), never sooner than the provider asked."""
    base = min(3600, 30 * 2**attempt_count)
    return max(base * 3 // 4 + secrets.randbelow(base // 2 + 1), int(retry_after or 0))


def opened(items):
    """The person opened in-app notices, from the list or by reaching the page one points to: the first opening of each
    is recorded, whatever its delivery status (one cancelled because its subject was settled too), and each status
    moves as delivery_transition says. It is the only receipt there is: no provider reports back. One statement however
    many: the business page opens every approval and decision notice at once."""
    now = timezone.now()
    return items.filter(opened_at__isnull=True).update(
        opened_at=now,
        updated_at=now,
        status=Case(
            *[When(status=s, then=Value(delivery_transition(s, "opened"))) for s in DELIVERY_STATUSES],
            default=F("status"),
        ),
    )
