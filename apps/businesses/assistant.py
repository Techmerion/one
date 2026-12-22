"""The office's assistant and its keys (asked what it may do: send numbers, deadlines
and payments; send messages and files to clients; read the list and what waits; read the clients' messages and files).

The assistant («Βοηθός γραφείου», Person.agent) is one member of staff of the firm, made with the firm's first key. It
handles the clients as every member of staff does, through its own memberships, so each rule of a client's pages
applies to what it does there, and an administrator takes a client from it or deactivates it as anyone else. It never
signs in: it has no device, no link is ever issued for it, and it gets no notices. The office's automations and agent
act as the assistant only through a key (core/office_api.py), with the permissions an administrator chose for that key,
from the networks named, until it expires or is revoked. A key is shown once; only its hash is kept."""

import ipaddress
import secrets
import uuid
from contextlib import contextmanager
from datetime import timedelta
from django.conf import settings
from django.db import transaction
from django.http import Http404
from django.utils import timezone
from core.crypto import token_digest
from core.errors import DomainError
from core.validation import text
from .models import FirmEvent, FirmStaff, OfficeKey

ASSISTANT_NAME = "Βοηθός γραφείου"
# What a key may do, chosen when it is made: the names the API, the agent connector and the settings page use.
SCOPES = {
    "clients:read": "Βλέπει τους πελάτες και τι περιμένει σε καθέναν",
    "content:read": "Διαβάζει τα μηνύματα και τα αρχεία των πελατών",
    "numbers:write": "Στέλνει τα νούμερα των πελατών (έσοδα, έξοδα, ΦΠΑ) και ορίζει αν πηγαίνουν ανά μήνα ή τρίμηνο",
    "obligations:write": "Στέλνει προθεσμίες και πληρωμές",
    "messages:write": "Στέλνει μηνύματα στους πελάτες",
    "files:write": "Στέλνει αρχεία στους πελάτες",
    "requests:write": "Ζητά έγγραφα από τους πελάτες και κλείνει όσα παρέλαβε το γραφείο",
    "activity:read": "Βλέπει τη δραστηριότητα και τις αλλαγές ασφαλείας κάθε πελάτη",
}
# Off on a new key unless an administrator ticks it.
UNTICKED = {"activity:read"}
LIFETIMES = (30, 90, 365)
DEFAULT_LIFETIME = 30  # the form as it opens must make a key: one that reads content from anywhere lives 30 days (check_reach)
MOST_NETWORKS = 10
NETWORKS_HELP = (
    "Γράψτε διευθύνσεις IP ή περιοχές, χωρισμένες με κόμμα, π.χ. «203.0.113.7, 10.0.0.0/24»: έως 10. "
    "Κενό: από οπουδήποτε."
)
# The scopes that read what the clients wrote and sent (their messages and files; core/office_api.py). A key with one
# of them reaches every client's content, so it is not also both long-lived and usable from anywhere: it lasts the shortest lifetime, or it names the office's own addresses. A new scope that reads messages or
# files is added here.
CONTENT_SCOPES = {"content:read"}
SHORTEST_LIFETIME = min(LIFETIMES)
# An address list counts as a restriction only when each range is an office's, not a country's: at most a /16 of
# IPv4 addresses or a /48 of IPv6 ones.
NARROWEST_PREFIX = {4: 16, 6: 48}
# IPv6 ranges that carry the whole IPv4 space inside them (mapped, compatible, NAT64): a /96 of these is every IPv4
# address, so none counts as the office's own, whatever its prefix.
IPV4_INSIDE_IPV6 = (ipaddress.ip_network("::/8"), ipaddress.ip_network("64:ff9b::/96"))
TOO_BROAD = (
    f"Ένα κλειδί που διαβάζει τα μηνύματα και τα αρχεία των πελατών ισχύει έως {SHORTEST_LIFETIME} ημέρες, "
    "εκτός αν ορίσετε από ποιες διευθύνσεις χρησιμοποιείται. Διαλέξτε διάρκεια "
    f"{SHORTEST_LIFETIME} ημερών ή συμπληρώστε «Μόνο από αυτές τις διευθύνσεις»."
)
TOO_WIDE = (
    f"Για κλειδί που διαβάζει μηνύματα και αρχεία με διάρκεια πάνω από {SHORTEST_LIFETIME} ημέρες, γράψτε τις "
    "διευθύνσεις του γραφείου: κάθε περιοχή έως /16 (IPv4) ή /48 (IPv6)."
)
PREFIX = "tmk_"
REFUSED = "Το κλειδί δεν ισχύει."
RATE = 240  # requests a minute for one key: an automation for 500 clients needs about 20 calls of 25 clients
FAILED_TRIES = 30  # refused keys from one address in five minutes, before that address waits


def assistant_of(firm_id):
    """The firm's assistant as a member of staff, active or not, or None."""
    return FirmStaff.objects.filter(firm_id=firm_id, person__agent=True).select_related("person").first()


def _assistant(actor, device):
    """Inside the key's transaction, under the firm lock: the firm's assistant, made now if the firm has none and given
    every client the administrator handles, with every right but payroll, as a new member of staff is
    (give_every_client); an administrator gives it payroll on a client's page.
    Returns (staff, clients given now)."""
    from apps.accounts.models import Person
    from .services import firm_admin_locked, give_every_client

    admin = firm_admin_locked(actor, device)
    staff = assistant_of(admin.firm_id)
    if staff:
        if not staff.active:
            raise DomainError(
                "assistant_inactive",
                "Ο βοηθός γραφείου είναι απενεργοποιημένος: επαναφέρετέ τον από το "
                "«Προσωπικό» και φτιάξτε μετά το κλειδί.",
                409,
            )
        return staff, 0
    person = Person(
        username=uuid.uuid4().hex,
        email=f"assistant-{admin.firm_id}@agent.invalid",
        first_name=ASSISTANT_NAME,
        agent=True,
    )
    person.set_unusable_password()
    person.save()
    staff = FirmStaff.objects.create(firm=admin.firm, person=person, role="staff")
    FirmEvent.objects.create(firm=admin.firm, actor=actor, action="assistant.added", subject=str(staff.id))
    given, _invitation, _token = give_every_client(actor, staff.id, device)
    return staff, given


def networks_from(value):
    """The addresses or ranges a key may be used from, as the office writes them («203.0.113.7, 10.0.0.0/24») or sends
    them (a list); none: from anywhere."""
    if isinstance(value, str):
        value = [part for part in value.replace(";", ",").replace("\n", ",").split(",") if part.strip()]
    if not isinstance(value, (list, tuple)) or len(value) > MOST_NETWORKS:
        raise DomainError("invalid_networks", NETWORKS_HELP)
    networks = set()
    for part in value:
        try:
            networks.add(str(ipaddress.ip_network(part.strip(), strict=False)))
        except (AttributeError, ValueError):
            raise DomainError("invalid_networks", NETWORKS_HELP)
    return sorted(networks)


def check_reach(scopes, days, networks):
    """KEY-07, for every new key: one that reads the clients' content is short-lived or tied to the office's addresses.
    `networks` as networks_from returns them. Keys made before the rule are not looked at again: they end when they
    expire or are revoked."""
    if not CONTENT_SCOPES & set(scopes) or int(days) <= SHORTEST_LIFETIME:
        return
    if not networks:
        raise DomainError("key_too_broad", TOO_BROAD)
    for network in map(ipaddress.ip_network, networks):
        if network.prefixlen < NARROWEST_PREFIX[network.version]:
            raise DomainError("key_too_broad", TOO_WIDE)
        if network.version == 6 and any(network.overlaps(wide) for wide in IPV4_INSIDE_IPV6):
            raise DomainError("key_too_broad", TOO_WIDE)


def issue_key(actor, device, name, scopes, days=DEFAULT_LIFETIME, networks=(), reference=""):
    """A new key for the firm's assistant, by an administrator. Returns (key, its secret, shown once and never kept,
    clients given to an assistant made now). When `reference` (a form's send code) is supplied, a repeat POST with the
    same reference is refused with 409 instead of silently issuing a second active key after a lost response."""
    from .services import firm_staff

    firm_staff(actor, admin=True)
    name = text(name or "", 120, "invalid_key_name").strip()
    if not name:
        raise DomainError("key_name_required", "Δώστε ένα όνομα στο κλειδί, π.χ. «Αυτοματισμός myDATA».")
    scopes = [scopes] if isinstance(scopes, str) else scopes
    if (
        not isinstance(scopes, (list, tuple))
        or not scopes
        or not all(isinstance(s, str) and s in SCOPES for s in scopes)
    ):
        raise DomainError("invalid_scopes", "Διαλέξτε τι θα επιτρέπει το κλειδί.")
    if str(days) not in {str(d) for d in LIFETIMES}:
        raise DomainError("invalid_lifetime", "Διάρκεια 30, 90 ή 365 ημέρες.")
    networks = networks_from(networks)
    check_reach(scopes, days, networks)
    reference = text(reference or "", 80, "invalid_key_reference").strip()
    secret = PREFIX + secrets.token_urlsafe(32)
    with transaction.atomic():
        staff, given = _assistant(actor, device)
        if (
            reference
            and FirmEvent.objects.filter(
                firm_id=staff.firm_id, action="office_key.ref", subject=reference
            ).exists()
        ):
            raise DomainError(
                "key_already_issued",
                "Αυτό το αίτημα έχει ήδη εκτελεστεί και το κλειδί δεν μπορεί να εμφανιστεί ξανά. "
                "Ανανεώστε τη σελίδα, ανακαλέστε το από τη λίστα των κλειδιών και εκδώστε νέο.",
                409,
            )
        key = OfficeKey.objects.create(
            firm_id=staff.firm_id,
            person_id=staff.person_id,
            name=name,
            token_hash=token_digest(settings.TOKEN_PEPPER, secret, "office-key"),
            scopes=sorted(set(scopes)),
            networks=networks,
            created_by=actor,
            expires_at=timezone.now() + timedelta(days=int(days)),
        )
        FirmEvent.objects.create(
            firm_id=staff.firm_id, actor=actor, action="office_key.issued", subject=str(key.id)
        )
        if reference:
            FirmEvent.objects.create(
                firm_id=staff.firm_id, actor=actor, action="office_key.ref", subject=reference
            )
    return key, secret, given


def revoke_key(actor, device, key_id):
    """Wait for an admitted short write, then stop the key. No key write can commit after this revocation completes."""
    from .services import firm_admin_locked

    with transaction.atomic():
        admin = firm_admin_locked(actor, device)
        key = OfficeKey.objects.select_for_update().filter(id=key_id, firm_id=admin.firm_id).first()
        if not key:
            raise Http404
        if key.revoked_at is None:
            key.revoked_at, key.revoked_by = timezone.now(), actor
            key.save(update_fields=["revoked_at", "revoked_by"])
            FirmEvent.objects.create(
                firm_id=admin.firm_id, actor=actor, action="office_key.revoked", subject=str(key.id)
            )
    return key


def live(key, now=None):
    """Unrevoked and unexpired, and its assistant still an active member of staff of its firm, read again each time: a
    deactivated assistant stops every key of the firm."""
    now = now or timezone.now()
    return (
        key.revoked_at is None
        and key.expires_at > now
        and key.person.agent
        and key.person.is_active
        and FirmStaff.objects.filter(firm_id=key.firm_id, person_id=key.person_id, active=True).exists()
    )


def authenticate(request, scope):
    """The key a request carries (Authorization: Bearer tmk_…), live, allowing `scope` (None: any live key) and used
    from a network it names. Whatever is wrong with a key, the answer only says it was refused."""
    from apps.accounts.services import limit
    from core.client import _ip, _within, client_ip

    auth = request.headers.get("Authorization", "")
    secret = auth[7:].strip() if auth.startswith("Bearer ") else ""
    key = None
    if secret.startswith(PREFIX) and len(secret) <= 100:
        key = (
            OfficeKey.objects.select_related("person")
            .filter(token_hash=token_digest(settings.TOKEN_PEPPER, secret, "office-key"))
            .first()
        )
    now = timezone.now()
    if key:  # for the security log's line, should the key be refused below (core/office_api.py)
        from core.security_log import known

        known(request, key=key.id)
    if not key or not live(key, now):
        limit("office-key-refused:" + client_ip(request), FAILED_TRIES, 300, request=request)
        raise DomainError("office_key_refused", REFUSED, 401)
    if key.networks and not _within(_ip(client_ip(request)), key.networks):
        raise DomainError("office_key_network", "Το κλειδί δεν χρησιμοποιείται από αυτή τη διεύθυνση.", 403)
    if scope and scope not in key.scopes:
        raise DomainError("office_key_scope", "Το κλειδί δεν επιτρέπει αυτή την ενέργεια.", 403)
    limit("office-key:" + str(key.id), RATE, 60, request=request, ids={"key": key.id})
    if not key.last_used_at or now - key.last_used_at > timedelta(minutes=1):
        OfficeKey.objects.filter(id=key.id).update(last_used_at=now)
    return key


def still_live(key):
    """Again inside a client's transaction, under its lock: a revocation, an expiry or a deactivation that committed
    while the request waited wins over the check made before it."""
    fresh = OfficeKey.objects.select_related("person").filter(id=key.id).first()
    if not fresh or not live(fresh):
        raise DomainError("office_key_refused", REFUSED, 401)


@contextmanager
def write_gate(key):
    """Order each short API write with revocation on this key, before taking a client lock.

    No network/storage I/O belongs here. Writers do not take the firm's row lock; revocation takes firm then key.
    Different keys and reads remain independent, and a batch releases this gate after each client item.
    """
    with transaction.atomic():
        fresh = (
            OfficeKey.objects.select_for_update(of=("self",))
            .select_related("person")
            .filter(id=key.id)
            .first()
        )
        if not fresh or not live(fresh):
            raise DomainError("office_key_refused", REFUSED, 401)
        yield
