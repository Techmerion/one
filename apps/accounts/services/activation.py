"""Account services: activation."""

from ..models import Activation
from ..models import Device
from ..models import Invitation
from ..models import Person
from apps.audit.services import lock_audit_chain
from apps.audit.services import record
from apps.businesses.models import FirmStaff
from apps.businesses.models import Membership
from core.client import client_ip
from core.crypto import token_digest
from core.errors import DomainError
from core.policy import OFFICE
from core.tenancy import tenant_context
from core.validation import text
from datetime import timedelta
from django.conf import settings
from django.db import transaction
from django.utils import timezone
import secrets
from ._common import DEVICE_GONE, _pkg, _uuid
from .devices import (
    DEVICE_LIMIT,
    DEVICE_LIMIT_TEXT,
    _lock_side_channels,
    active_devices,
    replace_or_check_devices,
)
from .invitations import OFFICE_GIVES_LINK, limit
from .pin import (
    PIN_MISMATCH,
    PIN_OBVIOUS,
    PIN_TRIES,
    _pin,
    obvious_pin,
    pin_record,
    pinned_device,
)


def _terms_version():
    """Read apps.accounts.services.TERMS_VERSION dynamically so monkeypatches on the package apply."""
    return _pkg().TERMS_VERSION


def browser_binding(request):
    if not request.session.session_key:
        request.session.create()
    return token_digest(settings.TOKEN_PEPPER, request.session.session_key, "activation-browser")


# On a Windows computer Techmerion One is the Windows app, never a page in the browser (until then a browser
# on Windows could take the link too, and on the office's computer it did, while the person opened the app installed
# beside it, which asked for a PIN it could not have). So where the server offers the app (settings.WINDOWS_APP_FILE),
# a browser on Windows starts no activation: the link's page shows the app's two steps only, and the link stays whole
# for the app. Not a secret's protection (a browser can call itself anything): it keeps the device key in the one place
# the person opens. A Mac and a phone have no program of ours and keep their browser.
WINDOWS_APP_ONLY = (
    "Σε υπολογιστή με Windows το Τεκμήριον One ενεργοποιείται μόνο μέσα στην εφαρμογή του. Στη σελίδα του "
    "συνδέσμου πατήστε «Άνοιγμα στην εφαρμογή»."
)


def app_only_here(request):
    """A browser on a Windows computer, while this server offers the Windows app: the app says TechmerionOne/ in its
    name (TechmerionOne/<version>), a browser on Windows says Windows NT without it."""
    from ..invitation_mail import windows_app_available

    agent = request.META.get("HTTP_USER_AGENT", "")
    return "Windows NT" in agent and "TechmerionOne/" not in agent and windows_app_available()


def begin_activation(request, invitation_id, token, terms_version):
    """The one-time link starts the activation in this browser, with the terms accepted ("Αποδέχομαι"). There are no
    email or SMS codes: the link is the secret, and the first device to finish with it and
    then be used keeps it. A link whose new device was never used (the last answer, with its key, lost) starts again
    and that device is locked. A second use of a link whose device was used
    is refused and raises an office alert with both IP addresses, so a client who finds their link used can be helped
    at once. A refused link says what happened to it, to the holder of its token only (_not_holding)."""
    limit("activate-ip:" + client_ip(request), maximum=20, request=request)
    if app_only_here(request):  # nothing is spent: the same link then activates the app
        raise DomainError("windows_app_only", WINDOWS_APP_ONLY, 409)
    if terms_version != _terms_version():
        raise DomainError(
            "terms_outdated", "Οι όροι άλλαξαν. Ανανεώστε τη σελίδα και διαβάστε τους ξανά.", 409
        )
    with transaction.atomic():
        business_id = (
            Invitation.objects.filter(id=invitation_id).values_list("business_id", flat=True).first()
        )
        if not business_id:
            raise DomainError("invalid_invitation", LINK_NOT_RECOGNISED, 400)
        with tenant_context(business_id):
            lock_audit_chain()  # lock order rule: audit chain first, then the invitation (as in activation)
            from django.db.models import Q

            invitation = (
                Invitation.objects.select_for_update(of=("self",))
                .filter(
                    Q(used_at__isnull=True)
                    | Q(device__confirmed_at__isnull=True, device__revoked_at__isnull=True),
                    id=invitation_id,
                    token_hash=token_digest(settings.TOKEN_PEPPER, token, "invite"),
                    revoked_at__isnull=True,
                    expires_at__gt=timezone.now(),
                    person__agent=False,
                )
                .first()
            )
            if invitation and invitation.client_issued and _elsewhere(invitation):
                raise DomainError("invitee_known_elsewhere", OFFICE_GIVES_LINK, 409)  # _office_takes_over
            if invitation and invitation.used_at and not _pkg()._never_used(invitation):
                invitation = None  # its device was opened meanwhile: the link is spent after all
            if invitation:
                # A signed-in holder of the person's device is the device the link adds its business to, and the page
                # asks it for no new PIN (known_device). A signed-out one chooses a new PIN: the link makes a new
                # device there in place of the held one (finish_activation, _left_behind).
                known = _pkg()._browser_device(request, invitation) is not None
                now = timezone.now()
                # An unfinished activation on older terms can never finish (verified_activation refuses it): this
                # fresh "Αποδέχομαι" replaces it instead of waiting out its ten minutes.
                Activation.objects.filter(
                    invitation=invitation, consumed_at__isnull=True, expires_at__gt=now
                ).exclude(terms_version=terms_version).update(expires_at=now)
                live = Activation.objects.filter(
                    invitation=invitation, consumed_at__isnull=True, expires_at__gt=now
                ).first()
                if live and live.browser_hash == browser_binding(request):
                    live.known_device = known
                    return live  # the same browser came back (a reload): carry on
                if live:
                    raise DomainError(
                        "activation_already_started",
                        # Also what the Windows app reads when it was closed between the terms and the PIN: every
                        # start of the app forgets what its last window held.
                        "Η ενεργοποίηση έχει ήδη ξεκινήσει, σε άλλον browser ή πριν κλείσει η εφαρμογή. "
                        "Συνεχίστε εκεί ή δοκιμάστε ξανά σε 10 λεπτά.",
                        409,
                    )
                step = Activation.objects.create(
                    invitation=invitation,
                    browser_hash=browser_binding(request),
                    terms_version=terms_version,
                    expires_at=timezone.now() + timedelta(minutes=10),
                )
                step.known_device = known
                return step
            used = _report_reused_link(request, invitation_id, token)
            if not used:
                raise DomainError("invalid_invitation", _not_holding(invitation_id, token), 400)
    # Raised after commit, so the office alert is kept.
    raise DomainError(
        "invitation_already_used",
        LINK_USED.format(sent=_when(used.created_at), used=_when(used.used_at)),
        409,
    )


# A refused link says which link it is (the day and time it was sent) and what happened to it, and what to do next.
# That morning an old link, opened three times instead of the new one, was answered only "already used, call the
# office", and nobody could tell which link it was. Only the holder of the link's token learns its state; a wrong token
# or id is "not recognised", whichever it is (DEVICE-08).
LINK_NOT_RECOGNISED = (
    "Ο σύνδεσμος δεν αναγνωρίστηκε. Ανοίξτε τον ολόκληρο, όπως ακριβώς σας ήρθε· αν πάλι δεν ανοίγει, ζητήστε νέο "
    "από όποιον σας τον έστειλε."
)


LINK_USED = (
    "Αυτός ο σύνδεσμος (της {sent}) ενεργοποίησε ήδη μια συσκευή στις {used}· κάθε σύνδεσμος ενεργοποιεί μία μόνο "
    "φορά. Αν σας ήρθε νεότερος σύνδεσμος, ανοίξτε εκείνον. Αν δεν τον χρησιμοποιήσατε εσείς, καλέστε αμέσως το "
    "γραφείο."
)


LINK_EXPIRED = "Αυτός ο σύνδεσμος (της {sent}) έληξε στις {ended}. Ζητήστε νέο από όποιον σας τον έστειλε."


LINK_CANCELLED = (
    "Αυτός ο σύνδεσμος (της {sent}) ακυρώθηκε στις {ended}. Αν σας ήρθε νεότερος σύνδεσμος, ανοίξτε εκείνον· "
    "αλλιώς ζητήστε νέο από όποιον σας τον έστειλε."
)


def _when(moment):
    return timezone.localtime(moment).strftime("%d/%m, %H:%M")


def _not_holding(invitation_id, token):
    """Inside the business's scope: why a link that is neither open nor spent cannot start, in its holder's words.
    Cancelled (by a newer link, the office or a lock) or expired is said only to the right token."""
    ended = Invitation.objects.filter(
        id=invitation_id, token_hash=token_digest(settings.TOKEN_PEPPER, token, "invite")
    ).first()
    if ended and ended.revoked_at:
        return LINK_CANCELLED.format(sent=_when(ended.created_at), ended=_when(ended.revoked_at))
    if ended and ended.expires_at <= timezone.now():
        return LINK_EXPIRED.format(sent=_when(ended.created_at), ended=_when(ended.expires_at))
    return LINK_NOT_RECOGNISED


def _report_reused_link(request, invitation_id, token):
    """Inside the business write lock. The genuine link (right token) of an invitation that already activated a
    device: one open alert per invitation, naming where it was used and where it is being used again."""
    used = Invitation.objects.filter(
        id=invitation_id,
        token_hash=token_digest(settings.TOKEN_PEPPER, token, "invite"),
        used_at__isnull=False,
    ).first()
    if not used:
        return None
    from core.security_log import known

    known(request, person=used.person_id)
    from apps.businesses.services import raise_alert

    raise_alert(
        "invitation_reused",
        "invitation",
        used.id,
        f"πρώτη χρήση {used.used_ip or '-'} · νέα προσπάθεια {client_ip(request) or '-'}",
    )
    record("invitation.reused", used.id, None, {}, "system")
    return used


def _never_used(invitation):
    """Inside the business write lock: a link whose device was made but never used (its key lost with the last answer)
    starts again. That device is locked, as nobody holds its key, and frees its place (DEVICE_LIMIT). The lock is
    recorded as any other, here and then at the person's other clients, which were told of the device; the
    person, who is starting again, is not told. Here it is theirs: they opened their link again."""
    from apps.notifications.security import recorded

    now = timezone.now()
    if not Device.objects.filter(
        id=invitation.device_id, confirmed_at__isnull=True, revoked_at__isnull=True
    ).update(revoked_at=now, unrecorded="device_locked"):
        return False  # opened (or locked) since it was read: the link stays spent and the device as it is
    recorded(
        "device.revoked",
        invitation.device_id,
        invitation.person,
        "device_locked",
        invitation.person,
        {"invitation": str(invitation.id), "never_used": True},
        told=False,
    )
    device_id = invitation.device_id
    transaction.on_commit(lambda: _pkg().recorded_elsewhere(Device.objects.get(id=device_id)))
    record("device.never_used", invitation.device_id, None, {"invitation": str(invitation.id)}, "system")
    invitation.used_at, invitation.device = None, None
    invitation.save(update_fields=["used_at", "device"])
    return True


def accept_terms(request, version):
    """A signed-in person on an activated device accepts a new version of the terms. Recorded in the audit chain of
    every business they act in, as at activation."""
    if version != _terms_version():
        raise DomainError(
            "terms_outdated", "Οι όροι άλλαξαν. Ανανεώστε τη σελίδα και διαβάστε τους ξανά.", 409
        )
    from core.tenancy import identity_context

    person = request.user
    with identity_context(person.pk):
        business_ids = list(
            Membership.unscoped.filter(person=person, active=True).values_list("business_id", flat=True)
        )
    for business_id in business_ids:
        with tenant_context(business_id, person.pk):
            lock_audit_chain()
            record("terms.accepted", person.pk, person, {"version": version})
    Person.objects.filter(pk=person.pk).update(terms_version=version, terms_accepted_at=timezone.now())


# Words for an activation that ran out of time: a phone left in the background
# outlasts its ten minutes.
ACTIVATION_ENDED = "Η ενεργοποίηση έληξε ή δεν ισχύει πια. Ανοίξτε ξανά τον σύνδεσμο από την αρχή."


def verified_activation(request, activation_id):
    activation = (
        Activation.objects.select_for_update(of=("self",))
        .select_related("invitation__person")
        .filter(id=activation_id)
        .first()
    )
    now = timezone.now()
    if (
        not activation
        or activation.consumed_at
        or activation.expires_at <= now
        or activation.terms_version != _terms_version()
        or activation.browser_hash != browser_binding(request)
        or activation.invitation.used_at
        or activation.invitation.revoked_at
        or not activation.invitation.person.is_active
    ):
        raise DomainError("activation_not_verified", ACTIVATION_ENDED)
    return activation


def _activation_business(activation_id):
    """Business of an activation, read without row locks so the PIN step can take the business (audit chain) lock
    first, like every other write path, before locking the activation."""
    business_id = (
        Activation.objects.filter(id=activation_id).values_list("invitation__business_id", flat=True).first()
        if _uuid(activation_id)
        else None
    )
    if not business_id:
        raise DomainError("activation_not_verified", ACTIVATION_ENDED)
    return business_id


def finish_activation(request, activation_id, pin, repeat, label):
    """The activation's last step, after «Αποδέχομαι»: the PIN the person chose for a new device, typed twice. A
    browser that already is the person's device and is signed in (its PIN typed for this session) is asked for none:
    the link adds its business to that device."""
    label = text(label, 120, "label_too_long")
    with transaction.atomic(), tenant_context(_activation_business(activation_id)):
        lock_audit_chain()  # lock order: business first, then the activation (as in end_membership)
        activation = verified_activation(request, activation_id)
        retired = _office_takes_over(activation.invitation)
        current = _pkg()._browser_device(request, activation.invitation)
        if current:
            # This browser is already the person's device, signed in: the new business is added to it. A second
            # device took over the browser's one device key, and the first business left the browser with the old one.
            # The device is locked before the person, as sign-in locks them, and proved again: one revoked or replaced
            # meanwhile refuses the link without spending it.
            Device.objects.select_for_update(no_key=True).filter(id=current.id).first()
            device, key = _pkg()._browser_device(request, activation.invitation), request._device_key_raw
            if not device:
                raise DomainError("device_revoked", DEVICE_GONE, 409)
        else:
            pin = _pin(pin)
            if repeat != pin:
                raise DomainError("pin_mismatch", PIN_MISMATCH)
            if obvious_pin(pin):  # nothing is spent: the activation waits for another PIN
                raise DomainError("pin_obvious", PIN_OBVIOUS)
            # A new device and its key, sent with this answer. If the answer is lost, the device is never used and the
            # link, opened again, starts over (begin_activation, _never_used), with a new PIN.
            replace_or_check_devices(activation.invitation, _left_behind(request, activation.invitation))
            secret = secrets.token_urlsafe(32)
            device = Device.objects.create(
                person=activation.invitation.person,
                label=label,
                key_type="pin",
                pin_hash=token_digest(settings.TOKEN_PEPPER, secret, "device-pin"),
                passcode_hash=pin_record(secret, pin),
                client_made=activation.invitation.client_issued,
            )
            key = f"{device.id}.{secret}"
        retired = _complete_activation(request, activation, device, key, new=not current, retired=retired)
        if (
            not current
        ):  # the person's other clients learn of it after this commits; a restart leaves it to the sweep
            Device.objects.filter(id=device.id).update(
                unrecorded="device_replaced" if activation.invitation.replaces_devices else "device_activated"
            )
    for item in retired:  # each locked key at the person's other clients too
        _pkg().recorded_elsewhere(Device.objects.get(id=item.id))
    if not current:
        _pkg().recorded_elsewhere(Device.objects.get(id=device.id))
    return device


def _elsewhere(invitation):
    """Inside the business write lock: whether the link's person is, or was, a member of another client (the person's
    own rows are read, as at sign-in; the office's own memberships are not clients). A former client counts: leaving it
    does not take back a key its owner's link made, which would otherwise open the next client."""
    with tenant_context(invitation.business_id, invitation.person_id):
        return (
            Membership.unscoped.filter(person_id=invitation.person_id)
            .exclude(role__in=OFFICE)
            .exclude(business_id=invitation.business_id)
            .exists()
        )


def _office_takes_over(invitation, keep=None):
    """A key made with a client owner's link opens one client only: the owner saw
    that link and may have used it, and a key opens every client of its person. So such a link no longer activates
    someone who is or was at another client, and the office's link that brings its person to a second client (or comes
    when they are at two) locks those keys and cancels the owner's links that could still make one: the person
    activates again with the office's link. Called before the device is made, and again in _complete_activation under
    the person's row lock (taken after the device's, as sign-in takes them), so a client's link and the office's
    finishing at once see each other. `keep`: the device being activated. Returns the devices locked, which
    _complete_activation records once the person is a member here and recorded_elsewhere at their other clients. The
    links go before the devices, in the order an activation takes them, its own before its device."""
    if not _elsewhere(invitation):
        return []
    if invitation.client_issued:
        raise DomainError("invitee_known_elsewhere", OFFICE_GIVES_LINK, 409)
    now = timezone.now()
    retired = []
    _pkg().cancel_enrolling(invitation.person_id, now, keep=invitation.id, client_issued=True)
    for device in (
        Device.objects.select_for_update(no_key=True)
        .filter(person_id=invitation.person_id, client_made=True, revoked_at__isnull=True)
        .exclude(id=keep)
        .order_by("id")
    ):
        for binding in _lock_side_channels(device):
            binding.revoked_at = now
            binding.save(update_fields=["revoked_at"])
            record(
                "channel.revoked_with_device", binding.id, None, {"invitation": str(invitation.id)}, "system"
            )
        device.revoked_at = now
        device.unrecorded = "device_locked"
        device.save(update_fields=["revoked_at", "unrecorded"])
        retired.append(device)
    return retired


INVALID_LINK = (
    "Ο σύνδεσμος δεν ισχύει: έληξε, ακυρώθηκε ή αντικαταστάθηκε από νεότερο. Ζητήστε νέο από όποιον σας "
    "τον έστειλε."
)


def _browser_device(request, invitation):
    """The device a link adds its business to: the invited person's live device that this browser holds (its device
    key) and is signed in as (its session), or None for a new device; a replacement link always makes a new one.
    Held but signed out, the link makes a new device too, with a new PIN. The new device takes over the
    browser's one device key, so the held one is locked in its place and is not left counted against the limit
    (_left_behind, replace_or_check_devices)."""
    from core.http import authenticated_device

    try:
        held = pinned_device(request)
    except DomainError:
        return None
    if (
        held.person_id != invitation.person_id
    ):  # its one device key would be overwritten: that person's device lost
        raise DomainError(
            "browser_held_by_another_person",
            "Αυτός ο browser είναι ήδη ενεργοποιημένος για άλλο "
            "πρόσωπο. Ανοίξτε τον σύνδεσμο σε άλλον browser ή στο κινητό σας.",
            409,
        )
    if invitation.replaces_devices:
        return None
    try:
        signed_in = authenticated_device(request, terms=False).id == held.id
    except DomainError:
        signed_in = False
    return held if signed_in else None


def _left_behind(request, invitation):
    """The invited person's live device that this browser holds while a link makes a new device in it (signed out:
    _browser_device): the one the new device's key replaces in the browser. None when the browser holds none."""
    try:
        held = pinned_device(request)
    except DomainError:
        return None
    return held if held.person_id == invitation.person_id else None


def _complete_activation(request, activation, device, key, new=True, retired=()):
    now = timezone.now()
    invitation = activation.invitation
    with tenant_context(invitation.business_id, invitation.person_id):
        lock_audit_chain()  # lock order: audit chain before membership and device rows
        # Re-read under the lock: the invitation may have been revoked while this ceremony ran.
        if not Invitation.objects.filter(
            id=invitation.id, used_at__isnull=True, revoked_at__isnull=True, expires_at__gt=now
        ).exists():
            raise DomainError("invitation_revoked", status=409)
        # A client's link never activates a device for an office person. The person's row is locked first, as
        # in add_staff: whichever of the two commits first, the other sees it.
        Person.objects.select_for_update(no_key=True).filter(pk=invitation.person_id).first()
        if (
            invitation.role not in OFFICE
            and FirmStaff.objects.filter(person_id=invitation.person_id).exists()
        ):
            raise DomainError("invitee_known_elsewhere", OFFICE_GIVES_LINK, 409)
        # A device locked by five wrong PINs ends every link of its person issued before the lock: only a link the
        # office gives afterwards activates again. sign_in cancels those links in a transaction of its own, after the
        # lock's, and a restart or a failure between the two left such a link working. A link that finishes
        # before the lock is committed was used in time, as if a moment earlier.
        if Device.objects.filter(
            person_id=invitation.person_id,
            passcode_failures__gte=PIN_TRIES,
            revoked_at__gte=invitation.created_at,
        ).exists():
            raise DomainError("invitation_revoked", INVALID_LINK, 409)
        retired = [
            *retired,
            *_office_takes_over(invitation, keep=device.id),
        ]  # again, now that the person is locked
        # Counted again under that lock, this device included: two activations at once each counted the devices
        # before the other one committed, and three were left. A replacement too: each of three at once
        # locked only the devices it saw and added its own.
        if active_devices(invitation.person_id) > DEVICE_LIMIT:
            raise DomainError("device_limit", DEVICE_LIMIT_TEXT, 409)
        existing = Membership.objects.filter(person_id=invitation.person_id).first()
        if existing and not existing.active and invitation.created_at <= existing.updated_at:
            # A revoked member comes back only through a fresh invitation issued after the revocation.
            raise DomainError("membership_revoked", status=409)
        added = not (existing and existing.active)
        # A device for a current member adds the device and leaves the membership as it is now: the link neither
        # broadens nor narrows it, and a change the office made since it was issued does not stop it.
        if added:
            if invitation.role == "owner" and Membership.objects.filter(role="owner", active=True).exists():
                raise DomainError("primary_owner_exists", status=409)
            Membership.objects.update_or_create(
                person=invitation.person,
                defaults={"role": invitation.role, "rights": invitation.rights, "active": True},
            )
        # The owner and the person are told (notifications/security.py): a link someone else used is noticed at once.
        # A device the person already had, used for a link here: the person added is the change, or nothing is.
        from apps.notifications.security import recorded

        change = (
            "person_added"
            if added
            else "device_replaced"
            if invitation.replaces_devices
            else "device_activated"
            if new
            else None
        )
        recorded(
            "device.activated",
            device.id,
            invitation.person,
            change,
            invitation.person,
            {"key_type": device.key_type},
        )
        for item in (
            retired
        ):  # the keys the office's link stopped (_office_takes_over): the person is told here, once;
            # the owner too if the key opened this business, that is if the person was a member here already
            recorded(
                "device.revoked",
                item.id,
                None,
                "device_locked",
                invitation.person,
                {"invitation": str(invitation.id), "client_made": True},
                "system",
                by="office",
                owners=not added,
            )
        record(
            "terms.accepted", invitation.person_id, invitation.person, {"version": activation.terms_version}
        )
        from core.digest import refresh_after_change

        refresh_after_change()  # «Ενεργός» on the office's start page at once (core/digest.py)
    Person.objects.filter(pk=invitation.person_id).update(
        terms_version=activation.terms_version, terms_accepted_at=now
    )
    activation.consumed_at = now
    activation.save(update_fields=["consumed_at"])
    invitation.used_at, invitation.device = now, device
    invitation.used_ip, invitation.used_agent = (
        client_ip(request) or None,
        request.META.get("HTTP_USER_AGENT", "")[:200],
    )
    invitation.save(update_fields=["used_at", "device", "used_ip", "used_agent"])
    _pkg().bind_session(request, device)
    # The key goes in this answer: the one the browser proved, sent again as at sign-in, or the new device's, made with
    # it. If the answer is lost, the new device is never used and its link starts over (begin_activation, _never_used).
    request._new_device_key = key
    return retired
