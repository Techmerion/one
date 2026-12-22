"""Account services: invitations."""

from ..models import Activation
from ..models import Invitation
from ..models import Person
from ..models import RateBucket
from apps.audit.services import lock_audit_chain
from apps.audit.services import record
from apps.businesses.models import FirmStaff
from apps.businesses.models import Membership
from core.crypto import token_digest
from core.errors import DomainError
from core.policy import OFFICE
from core.policy import RIGHTS
from core.policy import membership_for
from core.tenancy import current_scope
from core.validation import email_address
from datetime import datetime
from datetime import timedelta
from django.conf import settings
from django.db import transaction
from django.utils import timezone
import secrets
import uuid


def limit(key: str, maximum=5, seconds=900, request=None, ids=None):
    """`request` and `ids`: for the security log's line when the limit refuses (core/security_log.py), named by the
    limit's kind, the part of `key` before its colon; never by the address or id the key holds."""
    hashed = token_digest(settings.TOKEN_PEPPER, key, "rate")
    now = timezone.now()
    with transaction.atomic():
        bucket, _ = RateBucket.objects.get_or_create(
            key=hashed, defaults={"reset_at": now + timedelta(seconds=seconds)}
        )
        bucket = RateBucket.objects.select_for_update().get(pk=bucket.pk)
        if bucket.reset_at <= now:
            bucket.count, bucket.reset_at = 0, now + timedelta(seconds=seconds)
        bucket.count += 1
        bucket.save(update_fields=["count", "reset_at"])
        exceeded = bucket.count > maximum
    if exceeded:
        if request is not None:
            from core.security_log import security_event

            security_event(request, "rate_limited", key.split(":", 1)[0].replace("-", "_"), **(ids or {}))
        raise DomainError("rate_limited", "Πολλές προσπάθειες. Παρακαλούμε δοκιμάστε αργότερα.", 429)


LINK_CHANGED_SINCE = (
    "Για αυτό το πρόσωπο δημιουργήθηκε άλλη πρόσκληση αφού ανοίξατε τη σελίδα. Ανοίξτε ξανά τη σελίδα, δείτε "
    "την πρόσκληση που ισχύει και στείλτε νέα μόνο αν χρειάζεται."
)


LINK_NOT_CURRENT = (
    "Η πρόσκληση αυτή δεν ισχύει πια: αντικαταστάθηκε ή ακυρώθηκε. Ανοίξτε ξανά τη σελίδα για να δείτε αυτήν "
    "που ισχύει."
)


def page_moment(value):
    """Read the invitation form's timestamp. Older forms may omit it for a first invitation."""
    if value is None:
        return None
    try:
        moment = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        moment = None
    if moment is None or moment.tzinfo is None:
        raise DomainError("invitation_changed_since", LINK_CHANGED_SINCE, 409)
    return moment


def invite(actor, email: str, role: str, rights: list[str], seen=None):
    """`seen`: when the page of the form was made (page_moment), from the page only. A form whose page is older
    than the person's newest link here was filled in before that link: sent late, or sent again after a lost
    answer, it would put its own rights in place of the ones given since."""
    author = membership_for(actor, owner=True)
    if role not in {"owner", "representative", "helper", "employee"} or not set(rights) <= RIGHTS:
        raise DomainError("invalid_role_or_rights")
    if role == "owner" and author.role != "admin":
        raise DomainError("owner_replacement_requires_office", status=403)
    if role == "owner":
        rights = sorted(author.rights)  # an owner sees everything, as at the start
    if not set(rights) <= set(author.rights):
        raise DomainError("cannot_grant_unheld_rights", status=403)
    email = email_address(email)
    if role == "owner" and Membership.objects.filter(role="owner", active=True).exists():
        raise DomainError("primary_owner_exists", status=409)
    person, created = Person.objects.get_or_create(email=email, defaults={"username": uuid.uuid4().hex})
    if not created:
        lock_audit_chain()
        previous = Invitation.objects.filter(business_id=current_scope().business_id, person=person)
        # A legacy form may make a first invitation. Replacing a pending grant requires a current page.
        conflict = (
            previous.filter(created_at__gt=seen)
            if seen is not None
            else previous.filter(revoked_at__isnull=True, used_at__isnull=True)
        )
        if conflict.exists():
            raise DomainError("invitation_changed_since", LINK_CHANGED_SINCE, 409)
    if created:
        person.set_unusable_password()
        person.save(update_fields=["password"])
    elif FirmStaff.objects.filter(person=person).exists() or (
        author.role != "admin"
        and (
            Invitation.objects.filter(person=person).exclude(business_id=current_scope().business_id).exists()
            or Membership.objects.filter(person=person, active=True).exists()
        )
    ):
        # Whoever holds the link activates a device as this person, and the firm's own pages trust every device of a
        # staff member. So a client's link reaches only someone new or a former member of this business: never an
        # office person, someone another client was invited to, or a current member, whose devices the office issues.
        raise DomainError("invitee_known_elsewhere", OFFICE_GIVES_LINK, 409)
    if role == "owner" and Membership.objects.filter(person=person, active=True).exists():
        # Their link could never finish, as a link never changes a membership: made owner on the page.
        raise DomainError(
            "member_becomes_owner_here",
            "Το πρόσωπο έχει ήδη πρόσβαση εδώ: ορίστε το ιδιοκτήτη από την «Αλλαγή πρόσβασης» του.",
            409,
        )
    return issue_invitation(actor, person, role, rights, client=author.role not in OFFICE)


def renew_invitation(actor, invitation_id):
    """A fresh link in place of an unused one, for someone not yet a member here (the link lapsed, or its email never
    arrived). The old link and any activation it started stop at once; the person, role and rights stay, and the author
    must still be allowed to give them, as invite() checks. A device link for a member is the office's to issue again
    (extra_device_invitation). Only the link the pages show can be renewed: the person's newest one here, not ended.
    One that a later link replaced still carries the rights it was made with, and a page opened before the change
    still offers it: renewed, it gave those rights back. Read under the
    business's write lock, so a link made at the same moment is seen."""
    lock_audit_chain()
    old = (
        Invitation.objects.select_for_update()
        .select_related("person")
        .filter(
            id=invitation_id,
            business_id=current_scope().business_id,
            used_at__isnull=True,
            replaces_devices=False,
        )
        .exclude(role__in=OFFICE)
        .first()
    )
    if not old or Membership.objects.filter(person=old.person, active=True).exists():
        raise DomainError("not_found", status=404)
    newest = (
        Invitation.objects.filter(business_id=old.business_id, person=old.person)
        .order_by("-created_at", "-id")
        .values_list("id", flat=True)
        .first()
    )
    if old.revoked_at is not None or newest != old.id:
        raise DomainError("invitation_not_current", LINK_NOT_CURRENT, 409)
    now = timezone.now()
    Activation.objects.filter(invitation=old, consumed_at__isnull=True).update(expires_at=now)
    old.revoked_at = now
    old.save(update_fields=["revoked_at"])
    record("invitation.renewed", old.id, actor)
    return invite(actor, old.person.email, old.role, old.rights, seen=now)


LINK_LIFETIME = timedelta(
    days=3
)  # the 72 hours the terms promise, for every activation link a client is given


NO_LINK_FOR_ASSISTANT = (
    "Ο βοηθός γραφείου δεν συνδέεται με συσκευή: ενεργεί μόνο με τα κλειδιά του γραφείου "
    "(«Ρυθμίσεις γραφείου»)."
)


OFFICE_GIVES_LINK = "Για αυτό το πρόσωπο τον σύνδεσμο τον δίνει το γραφείο."


def issue_invitation(actor, person, role, rights, client=False):
    """Callers authorize first: invite() for client roles, businesses.services.assign_staff for office roles. Never for
    the office's assistant, which acts only through a key (apps/businesses/assistant.py). `client`: given by a client's
    owner (Invitation.client_issued)."""
    if person.agent:
        raise DomainError("assistant_never_signs_in", NO_LINK_FOR_ASSISTANT, 409)
    supersede_links(actor, person)
    token = secrets.token_urlsafe(32)
    invitation = Invitation.objects.create(
        business_id=current_scope().business_id,
        person=person,
        role=role,
        rights=sorted(set(rights)),
        token_hash=token_digest(settings.TOKEN_PEPPER, token, "invite"),
        expires_at=timezone.now() + LINK_LIFETIME,
        client_issued=client,
    )
    record("invitation.created", invitation.id, actor, {"role": role})
    return invitation, token


def supersede_links(actor, person):
    """A new link for a person at this business ends their earlier links here that could still make a device: not used
    yet, or used by a device never opened (begin_activation starts those again), each with its unfinished activations.
    The pages show only the newest link, so an older one could be cancelled from no page; opened first it gave the
    rights it was made with, and for a member it still added a device. So a link sent again, to
    correct the rights or after a lost answer, leaves one link that works. The person's links at other businesses
    stay. Under the business's write lock (the audit chain's), which every caller holds: two at once leave one."""
    from django.db.models import Q

    lock_audit_chain()
    now = timezone.now()
    ids = [
        earlier.id
        for earlier in Invitation.objects.select_for_update(of=("self",))
        .filter(
            Q(used_at__isnull=True) | Q(device__confirmed_at__isnull=True, device__revoked_at__isnull=True),
            business_id=current_scope().business_id,
            person=person,
            revoked_at__isnull=True,
        )
        .order_by("id")
    ]
    if not ids:
        return
    Activation.objects.filter(invitation_id__in=ids, consumed_at__isnull=True).update(expires_at=now)
    Invitation.objects.filter(id__in=ids).update(revoked_at=now)
    for invitation_id in ids:
        record("invitation.superseded", invitation_id, actor)


def activation_url(invitation, token):
    """The one-time link as the office hands it over: the full address, with the secret only in the fragment, which
    the browser never sends to a server."""
    return f"{settings.PUBLIC_ORIGIN}/activate/{invitation.id}/#ticket={token}"


def request_extra_device(actor):
    """A client cannot add a device on their own: this asks the office, which checks the request by phone."""
    member = membership_for(actor)
    from apps.businesses.services import raise_alert

    alert = raise_alert("device_request", "membership", member.id, "new_or_replacement_device")
    record("device.requested", member.id, actor)
    return alert


def extra_device_invitation(actor, person_id=None, replace=False):
    # Whoever holds a device link becomes that person, and a replacement also locks their devices: only a firm
    # administrator issues one (a clerk could take over an administrator).
    if membership_for(actor, office=True).role != "admin":
        raise DomainError(
            "office_admin_required", "Τον σύνδεσμο συσκευής τον δίνει διαχειριστής του γραφείου.", 403
        )
    if person_id is None:
        raise DomainError("person_required")
    member = Membership.objects.select_related("person").filter(person_id=int(person_id), active=True).first()
    if not member:
        raise DomainError("not_found", status=404)
    person = member.person
    if person.agent:  # whoever held the link would act as the office's assistant, beyond what its keys allow
        raise DomainError("assistant_never_signs_in", NO_LINK_FOR_ASSISTANT, 409)
    # No count of devices here: the link may be finished on one of the person's devices, adding none. A new device is
    # refused at the limit when it is created (replace_or_check_devices) and again when the activation commits.
    supersede_links(actor, person)
    token = secrets.token_urlsafe(32)
    item = Invitation.objects.create(
        business_id=current_scope().business_id,
        person=person,
        role=member.role,
        rights=member.rights,
        token_hash=token_digest(settings.TOKEN_PEPPER, token, "invite"),
        expires_at=timezone.now() + LINK_LIFETIME,
        replaces_devices=bool(replace),
    )
    record("device.activation_requested", item.id, actor, {"replaces_devices": bool(replace)})
    return item, token
