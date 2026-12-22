"""Account services: pin."""

from ..models import Device
from core.client import client_ip
from core.crypto import token_digest
from core.errors import DomainError
from django.conf import settings
from django.contrib.auth import login
from django.db import transaction
from django.utils import timezone
import re
import secrets
from ._common import DEVICE_GONE, PIN_TRIES, _pkg, _uuid
from .devices import _lock_side_channels
from .invitations import limit


PIN_FORMAT = "Το PIN είναι 6 ψηφία, μόνο αριθμοί."


PIN_MISMATCH = "Τα δύο PIN δεν είναι ίδια. Γράψτε το ίδιο PIN και στα δύο πεδία."


PIN_LOCKED = "Η συσκευή κλειδώθηκε μετά από 5 λάθος PIN. Ζητήστε από το γραφείο νέο σύνδεσμο ενεργοποίησης."


def _pin(value):
    """Six digits as typed; anything else is refused before any try is counted."""
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{6}", value):
        raise DomainError("pin_format", PIN_FORMAT)
    return value


PIN_OBVIOUS = (
    "Αυτό το PIN μαντεύεται εύκολα, όπως το 123456 ή το 111111. Επιλέξτε έξι ψηφία που δεν είναι στη σειρά "
    "και δεν επαναλαμβάνονται."
)


def obvious_pin(pin):
    """A PIN anyone would try first, refused when it is chosen (never at sign-in): one digit six times, a straight
    run up or down, a half or a pair repeated, or one of the common passwords Django's own validator ships (its
    list holds the six-digit ones people really use). With five tries, these are what a finder of the device has."""
    from django.contrib.auth.password_validation import CommonPasswordValidator

    digits = [int(c) for c in pin]
    steps = {(b - a) % 10 for a, b in zip(digits, digits[1:])}
    if steps in ({0}, {1}, {9}) or pin[:3] == pin[3:] or pin[:2] == pin[2:4] == pin[4:]:
        return True
    global _COMMON_PINS
    if _COMMON_PINS is None:
        _COMMON_PINS = frozenset(
            p for p in CommonPasswordValidator().passwords if re.fullmatch(r"[0-9]{6}", p)
        )
    return pin in _COMMON_PINS


_COMMON_PINS = None


def pin_digest(secret, pin):
    """The PIN tied to the secret of the device key cookie, which only the device holds (the server keeps the
    secret's own digest, pin_hash), under the server's pepper: without the cookie, a copy of the database cannot
    try the million PINs. What the server keeps is pin_record of it."""
    return token_digest(settings.TOKEN_PEPPER, secret + "\0" + pin, "device-passcode")


def pin_record(secret, pin):
    """What the server keeps of a PIN: Django's own password record (salted and costed; the first of
    PASSWORD_HASHERS, scrypt) of pin_digest. Tested code in place of a bare digest: should the
    database, the pepper and a device's cookie all leak, each of the million PINs still costs a scrypt."""
    from django.contrib.auth.hashers import make_password

    return make_password(pin_digest(secret, pin))


def pin_matches(record, secret, pin):
    from django.contrib.auth.hashers import check_password

    return bool(record) and check_password(pin_digest(secret, pin), record)


def _wrong_pin(left):
    if left == 1:
        return "Λάθος PIN. Μένει 1 προσπάθεια πριν κλειδώσει η συσκευή."
    return f"Λάθος PIN. Μένουν {left} προσπάθειες πριν κλειδώσει η συσκευή."


# The one sign-in cookie without a __Host- or __Secure- name, on purpose:
# - the installed Windows app keeps the cookie named exactly this between starts and deletes every other one
#  , so a key sent under a new name would be deleted at the app's next start and that
#   computer would need a new link. A rename needs an app release that keeps both names on every computer first;
# - __Host- needs Path=/, and the device's year-long secret would then travel with every request instead of the
#   sign-in routes alone; __Secure- only says it was set over https, which production already is;
# - what the name would prevent is small: a cookie planted from a sibling subdomain can name only a device its planter
#   already holds, whose PIN this browser's person does not know, so sign-in is refused here (a line in the security
#   log) and nothing opens. It is HttpOnly, Secure in production, SameSite=Lax and host-only.
DEVICE_KEY_COOKIE = "device_key"


def pinned_device(request):
    """The device this browser was activated as: its device key cookie, set at activation. The cookie is kept as
    request._device_key_raw, to be sent again at sign-in."""
    raw = request.COOKIES.get(DEVICE_KEY_COOKIE, "")
    device_id, _, secret = raw.partition(".")
    if _uuid(device_id) and secret:
        device = Device.objects.filter(id=device_id, revoked_at__isnull=True, person__is_active=True).first()
        if (
            device
            and device.pin_hash
            and secrets.compare_digest(
                device.pin_hash, token_digest(settings.TOKEN_PEPPER, secret, "device-pin")
            )
        ):
            request._device_key_raw = raw
            return device
        if (
            device
        ):  # a live device named with a key that does not open it: its id, for the security log's line
            from core.security_log import known

            known(request, device=device.id, person=device.person_id)
    raise DomainError(
        "device_not_approved",
        "Αυτή η συσκευή δεν έχει ενεργοποιηθεί. Ζητήστε από το γραφείο "
        "σύνδεσμο ενεργοποίησης για αυτή τη συσκευή.",
        401,
    )


def bind_session(request, device):
    login(request, device.person, backend="django.contrib.auth.backends.ModelBackend")
    request.session.cycle_key()
    binding = secrets.token_urlsafe(32)
    request.session["device_id"] = str(device.id)
    request.session["device_binding_hash"] = token_digest(settings.TOKEN_PEPPER, binding, "device-binding")
    request.session["device_proved_at"] = timezone.now().timestamp()
    request._new_device_binding = binding
    device.last_used_at = timezone.now()
    device.save(update_fields=["last_used_at"])


def sign_in(request, pin):
    """Sign-in on an activated device: its device key cookie and its PIN. A wrong PIN is counted on the device, in a
    transaction of its own so the count stays, and the fifth in a row locks the device as «Κλείδωμα» does: its push
    links go with it, so do the person's links not used yet, and the lock is recorded at each client of its person,
    whose owners are told. A right PIN starts the count again."""
    limit("auth-ip:" + client_ip(request), maximum=30, request=request)
    pin = _pin(pin)
    held = pinned_device(request)
    from core.security_log import known

    known(request, device=held.id, person=held.person_id)  # for the line a refusal below writes
    secret = request._device_key_raw.partition(".")[2]
    with transaction.atomic():
        # No key: an assignment that holds the person's row only key-shares this device, and sign-in then updates that
        # person (last login); a full lock here deadlocked the two.
        device = Device.objects.select_for_update(no_key=True).select_related("person").get(pk=held.pk)
        if device.revoked_at or not device.person.is_active:
            raise DomainError("device_revoked", DEVICE_GONE, 401)
        if pin_matches(device.passcode_hash, secret, pin):
            if device.passcode_failures:
                device.passcode_failures = 0
                device.save(update_fields=["passcode_failures"])
            _pkg().bind_session(request, device)
            request._new_device_key = request._device_key_raw  # sent again: a year from the last sign-in
            return device
        device.passcode_failures += 1
        left = PIN_TRIES - device.passcode_failures
        fields = ["passcode_failures"]
        if left <= 0:
            now = timezone.now()
            for binding in _lock_side_channels(
                device
            ):  # the device's row first, then its bindings (revoke_device)
                binding.revoked_at = now
                binding.save(update_fields=["revoked_at"])
            device.revoked_at, device.unrecorded = now, "device_locked"
            fields += ["revoked_at", "unrecorded"]
        device.save(update_fields=fields)
    # Raised after the commit, so the count and the lock are kept.
    if left <= 0:
        # As at every lock (revoke_device), the person's links that could still make a device go too: one waiting in
        # the mail of a phone someone else is trying would make them a new device. In a transaction of its own, after
        # the device's, as revoke_device takes the links before the device and the two must not wait on each other.
        # Only the links given up to the lock: one the office gives once the lock is committed is the person's way back
        # in, and this second transaction must not end it. A link older than the lock that this misses is refused by
        # the lock itself (finish_activation).
        with transaction.atomic():
            _pkg().cancel_enrolling(device.person_id, timezone.now(), issued_until=device.revoked_at)
        _pkg().recorded_elsewhere(device)  # a client it fails at is left to the sweep, as after a restart
        raise DomainError("device_locked_pin", PIN_LOCKED, 401)
    raise DomainError("wrong_pin", _wrong_pin(left), 401)
