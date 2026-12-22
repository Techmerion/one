"""Account services: devices."""

from ..models import Activation
from ..models import Device
from ..models import Invitation
from apps.audit.services import lock_audit_chain
from apps.audit.services import record
from apps.businesses.models import FirmStaff
from apps.businesses.models import Membership
from core.errors import DomainError
from core.policy import OFFICE
from core.policy import membership_for
from core.tenancy import current_scope
from core.tenancy import tenant_context
from django.utils import timezone
import logging
from ._common import PIN_TRIES, _pkg


def revoke_device(actor, device_id):
    """«Κλείδωμα»: the server stops serving the device, everywhere. Its push links go with it, and the person's links
    that can still make a device are cancelled: one waiting in the lost phone's mail would make a new device. Who may:
    the person, for a device of their own, and whoever opens «Άνθρωποι & συσκευές» here. Returns the device when the
    lock still has to be recorded at the person's other clients (recorded_elsewhere), for the view to do it."""
    from apps.notifications.security import recorded

    member = membership_for(actor)
    lock_audit_chain()
    device = Device.objects.filter(id=device_id).first()  # locked below, after the person's links
    if not device or not Membership.objects.filter(person=device.person, active=True).exists():
        raise DomainError("not_found", status=404)
    if device.person_id != actor.pk:
        member = membership_for(actor, "people", owner=True)  # someone else's: as the people page opens
    if (
        device.person_id != actor.pk
        and member.role not in OFFICE
        and FirmStaff.objects.filter(person_id=device.person_id).exists()
    ):
        # A device of the office's own staff: locked everywhere, it would close every client of the office. Also one
        # deactivated for now, who keeps their devices for reinstatement.
        raise DomainError("office_device", "Τις συσκευές του γραφείου τις κλειδώνει το γραφείο.", 403)
    if not device.revoked_at:
        # The person's links that could still make a device go first, then the device: an activation holds its link,
        # then its device, and the other order could make the two wait on each other.
        _pkg().cancel_enrolling(device.person_id, timezone.now())
        # NO KEY UPDATE: revoking only sets revoked_at, so foreign-key checks (e.g. pairing a binding to this device)
        # must not have to wait on this lock.
        device = Device.objects.select_for_update(no_key=True).get(id=device.id)
    if device.revoked_at:
        # Locked already, the same lock sent again (a lost answer): its time and record stay as they were, and the
        # work a restart left for the other clients is offered again.
        return device if device.unrecorded == "device_locked" else None
    now = timezone.now()
    channels = _lock_side_channels(
        device
    )  # lock order (as in rights changes): audit chain, then bindings, then writes
    device.revoked_at = now
    device.unrecorded = "device_locked"
    device.save(update_fields=["revoked_at", "unrecorded"])
    recorded("device.revoked", device.id, actor, "device_locked", device.person)
    for binding in channels:
        binding.revoked_at = now
        binding.save(update_fields=["revoked_at"])
        record("channel.revoked_with_device", binding.id, actor)
    return device


def recorded_elsewhere(device, own=False):
    """A device changes every client of its person: after it
    was made, or locked, each other client of theirs records the change and its owner is told; the person was told
    where it happened. One short transaction per client (tenant scopes never nest). A client that already holds the
    record (the one where it happened, or one done before a restart) is skipped; while one fails, the device stays
    marked (`unrecorded`) and the sweep tries again. The office's
    own people are left out: their devices are the office's matter (notifications/security.py). `own`: a lock the
    person made themselves, said as theirs; anything else, and a retry by the sweep, as made elsewhere."""
    from core.tenancy import identity_context
    from core.digest import refresh_after_change
    from apps.audit.models import AuditEvent
    from apps.notifications.security import recorded

    change = device.unrecorded
    if not change:
        return True
    event, at = (
        ("device.revoked", device.revoked_at)
        if change == "device_locked"
        else ("device.activated", device.created_at)
    )
    # A lock nobody made says why (notifications/security.py, BY_YOU): five wrong PINs in a row (sign_in), or the end
    # of passkeys (migration 0021). Nobody told the person anywhere, so the first client that records it does.
    reason = None
    if change == "device_locked" and not own:
        if device.key_type == "webauthn":
            reason = "passkeys_ended"
        elif device.passcode_failures >= PIN_TRIES:
            reason = "pin"
    told = False
    with identity_context(device.person_id):
        businesses = list(
            Membership.unscoped.filter(person_id=device.person_id, active=True)
            .exclude(role__in=OFFICE)
            .values_list("business_id", flat=True)
        )
    left = False
    for business_id in businesses:
        try:
            with tenant_context(business_id, device.person_id):
                lock_audit_chain()
                if AuditEvent.objects.filter(
                    event=event, object_id=str(device.id), created_at__gte=at
                ).exists():
                    continue
                if Membership.objects.filter(person_id=device.person_id, active=True).exists():
                    # Said as of the change, not of this recording; by no one here.
                    recorded(
                        event,
                        device.id,
                        device.person if own else None,
                        change,
                        device.person,
                        {"reason": reason} if reason else {"elsewhere": True},
                        "person" if own else "system",
                        told=bool(reason) and not told,
                        at=at,
                        by=reason,
                    )
                    told = told or bool(reason)
                    refresh_after_change()
        except Exception as exc:
            left = True
            logging.getLogger("techmerion.accounts").warning(
                "A device change was not recorded at a client: device %s, business %s, %s",
                device.id,
                business_id,
                type(exc).__name__,
            )
    if not left:
        Device.objects.filter(id=device.id, unrecorded=change).update(unrecorded="")
    return not left


def cancel_enrolling(person_id, now, keep=None, client_issued=None, issued_until=None):
    """Every link of the person that can still make a device, at every client: not used yet, or used by a device never
    opened, whose link starts over (begin_activation). Cancelled with their unfinished activations. `keep`: the link
    being finished now; `client_issued`: only the links a client's owner gave; `issued_until`: only the links given up
    to that moment (a PIN lock's own time, when the cancelling runs after the lock is committed)."""
    from django.db.models import Q

    links = Invitation.objects.filter(
        Q(used_at__isnull=True) | Q(device__confirmed_at__isnull=True, device__revoked_at__isnull=True),
        person_id=person_id,
        revoked_at__isnull=True,
    )
    if issued_until:
        links = links.filter(created_at__lte=issued_until)
    if keep:
        links = links.exclude(id=keep)
    if client_issued is not None:
        links = links.filter(client_issued=client_issued)
    ids = list(links.values_list("id", flat=True))
    Activation.objects.filter(invitation_id__in=ids, consumed_at__isnull=True).update(expires_at=now)
    Invitation.objects.filter(id__in=ids).update(revoked_at=now)


def end_membership(member):
    """Revoking a member also cancels everything still in flight for them in this business: pending invitations
    (including extra-device ones), unfinished activations and push links."""
    from ..models import ChannelBinding

    now = timezone.now()
    business_id = current_scope().business_id
    pending = Invitation.objects.filter(
        business_id=business_id, person=member.person, used_at__isnull=True, revoked_at__isnull=True
    )
    Activation.objects.filter(invitation__in=pending, consumed_at__isnull=True).update(expires_at=now)
    pending.update(revoked_at=now)
    ChannelBinding.objects.filter(business_id=business_id, person=member.person).update(revoked_at=now)


def _lock_side_channels(device, business_id=None):
    """A lost phone must not keep a back door: its push bindings go with it."""
    from ..models import ChannelBinding

    bindings = ChannelBinding.objects.filter(revoked_at__isnull=True, device=device)
    if business_id is not None:
        bindings = bindings.filter(business_id=business_id)
    return list(bindings.order_by("id").select_for_update())


# A person has at most two devices (say one personal, one for the company). Each
# device is activated by a one-time link from the office and keeps a device key cookie, which signs in together with
# the device's PIN (passkeys before). A new or replacement device is never self-service: the
# person asks, the office issues the activation, and a lost device is locked first.
DEVICE_LIMIT = 2


# What frees a place: a lock («Κλείδωμα») or a replacement link. The text names only what everyone can do.
DEVICE_LIMIT_TEXT = (
    "Υπάρχουν ήδη δύο συσκευές. Ανοίξτε τον σύνδεσμο σε μία από αυτές, ή ζητήστε από το γραφείο "
    "σύνδεσμο αντικατάστασης χαμένης συσκευής."
)


def active_devices(person_id):
    return Device.objects.filter(person_id=person_id, revoked_at__isnull=True).count()


def device_counts(person_ids):
    """Each person's working devices, as the limit counts them (every business: the limit is the person's)."""
    from django.db.models import Count

    rows = (
        Device.objects.filter(person_id__in=list(person_ids), revoked_at__isnull=True)
        .values("person_id")
        .annotate(n=Count("id"))
    )
    return {row["person_id"]: row["n"] for row in rows}


def check_device_limit(person_id):
    if active_devices(person_id) >= DEVICE_LIMIT:
        raise DomainError("device_limit", DEVICE_LIMIT_TEXT, 409)


def replace_or_check_devices(invitation, left_behind=None):
    """Before a new device is created: a replacement activation locks the person's earlier devices (the old phone is
    presumed lost, so its push links and the person's other links that could still make a device go too);
    any other activation must respect the limit. Nothing is carried to the
    new device: what it opens is its person's.
    `left_behind`: the person's device the browser holds, signed out, when an ordinary link makes a new one in it. It
    is locked first, as a replaced one is, and so frees its place; the person's other device and links stay."""
    now = timezone.now()
    if not invitation.replaces_devices:
        if left_behind:
            device = (
                Device.objects.select_for_update(no_key=True)
                .filter(id=left_behind.id, person_id=invitation.person_id, revoked_at__isnull=True)
                .first()
            )
            if device:
                _replace_device(device, invitation, now)
        check_device_limit(invitation.person_id)
        return
    # The links first, then the devices: the order every other lock keeps, so a link finishing at another
    # client, which holds its activation and waits for a device, is not waited for in turn.
    _pkg().cancel_enrolling(invitation.person_id, now, keep=invitation.id)
    for device in (
        Device.objects.select_for_update(no_key=True)
        .filter(person_id=invitation.person_id, revoked_at__isnull=True)
        .order_by("id")
    ):
        _replace_device(device, invitation, now)


def _replace_device(device, invitation, now):
    """Locks a device (its row held by the caller) that a link's new device replaces; its push links go with it."""
    for binding in _lock_side_channels(device):
        binding.revoked_at = now
        binding.save(update_fields=["revoked_at"])
        record("channel.revoked_with_device", binding.id, None, {"invitation": str(invitation.id)}, "system")
    device.revoked_at = now
    device.save(update_fields=["revoked_at"])
    record("device.replaced", device.id, None, {"invitation": str(invitation.id)}, "system")
