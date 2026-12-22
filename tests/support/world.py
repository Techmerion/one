"""The cast every test starts from, and the factories it is built with. Synthetic data only.

    Firm 1 (the office)                      Firm 2 (another office)
      admin  - firm administrator              admin2 - its administrator
      clerk  - staff, no payroll right
    Business A (firm 1): owner_a, rep (representative, no payroll), helper (documents and messages only),
                         admin and clerk as office members
    Business B (firm 1): owner_b, admin
    Business C (firm 2): owner_c, admin2

Every person has one activated device with access to each business they belong to, has accepted the current terms,
and signs in through `cast.client(label)`: a Django test client holding exactly what a finished activation leaves in
a browser (the session's device binding, the binding cookie and the device key cookie).
"""

import secrets
import uuid
from datetime import timedelta
from types import SimpleNamespace
from django.conf import settings
from django.test import Client
from django.utils import timezone
from core.crypto import token_digest
from core.policy import RIGHTS
from core.tenancy import tenant_context
from apps.accounts.models import Person, Device, Invitation, ServiceCredential
from apps.accounts.services import TERMS_VERSION
from apps.businesses.models import Firm, FirmStaff, Business, BusinessSettings, Membership

ALL = sorted(RIGHTS)
NO_PAYROLL = sorted(RIGHTS - {"payroll"})
AFM = {"A": "094000001", "B": "094000002", "C": "094000003"}


def unique_email(label):
    return f"{label}-{uuid.uuid4().hex[:12]}@example.test"


def person(label="person", terms=True):
    return Person.objects.create_user(
        username=uuid.uuid4().hex, email=unique_email(label), terms_version=TERMS_VERSION if terms else ""
    )


PIN = "135790"  # the PIN every device of the cast was activated with


def device(owner, label="Synthetic device", pin=PIN):
    """An activated device and the value of its device key cookie; it signs in with `pin`."""
    from apps.accounts.services import pin_record

    secret = secrets.token_urlsafe(32)
    item = Device.objects.create(
        person=owner,
        label=label,
        key_type="pin",
        pin_hash=token_digest(settings.TOKEN_PEPPER, secret, "device-pin"),
        passcode_hash=pin_record(secret, pin),
    )
    return item, f"{item.id}.{secret}"


def firm(name="Synthetic office"):
    return Firm.objects.create(name=name)


def business(owner_firm, name, afm, channels=("inapp", "email")):
    bid = uuid.uuid4()
    with tenant_context(bid):
        item = Business.objects.create(id=bid, firm=owner_firm, name=name, afm=afm, kads=["6920"])
        # No quiet hours, so a notice is due at once unless a test sets them.
        BusinessSettings.objects.create(channels=list(channels), quiet_start=0, quiet_end=0)
    return item


def member(biz, who, role, rights, active=True):
    with tenant_context(biz.id):
        return Membership.objects.create(person=who, role=role, rights=sorted(rights), active=active)


def spent_link(biz, who, role, rights, dev):
    """The used invitation an activation leaves behind."""
    now = timezone.now()
    return Invitation.objects.create(
        business_id=biz.id,
        person=who,
        role=role,
        rights=sorted(rights),
        token_hash=token_digest(settings.TOKEN_PEPPER, secrets.token_urlsafe(32), "invite"),
        expires_at=now + timedelta(days=3),
        used_at=now,
        device=dev,
    )


def staff(office, who, role="staff"):
    return FirmStaff.objects.create(firm=office, person=who, role=role)


def service_key(business_ids, scopes, hours=1, follows_firm=None):
    token = secrets.token_urlsafe(32)
    credential = ServiceCredential.objects.create(
        name="Synthetic service",
        scopes=list(scopes),
        token_hash=token_digest(settings.TOKEN_PEPPER, token, "service"),
        business_ids=[str(b) for b in business_ids],
        expires_at=timezone.now() + timedelta(hours=hours),
        follows_firm=follows_firm,
    )
    return credential, token


def browser(who, dev, key=None, ip=None, csrf=False, proved_at=None):
    """A browser left signed in by a finished activation on `dev`."""
    client = Client(enforce_csrf_checks=csrf, REMOTE_ADDR=ip or random_ip())
    client.force_login(who, backend="django.contrib.auth.backends.ModelBackend")
    binding = secrets.token_urlsafe(24)
    session = client.session
    session["device_id"] = str(dev.id)
    session["device_binding_hash"] = token_digest(settings.TOKEN_PEPPER, binding, "device-binding")
    session["device_proved_at"] = (proved_at or timezone.now()).timestamp()
    session.save()
    client.cookies["device_binding"] = binding
    if key:
        client.cookies["device_key"] = key
    return client


def random_ip():
    """Each client its own address: rate limits are per address and must not leak between tests."""
    return "10.%d.%d.%d" % tuple(secrets.randbelow(254) + 1 for _ in range(3))


def worker_headers(token):
    return {"authorization": "Bearer " + token}


class Cast(SimpleNamespace):
    def client(self, label, **kw):
        return browser(self.people[label], self.devices[label], self.keys[label], **kw)

    def page(self, biz, relative=""):
        return f"/b/{biz.id}/{relative}"


def build():
    cast = Cast(people={}, devices={}, keys={})
    cast.firm = firm("Synthetic office 1")
    cast.firm2 = firm("Synthetic office 2")
    cast.A = business(cast.firm, "SYNTHETIC Alpha", AFM["A"])
    cast.B = business(cast.firm, "SYNTHETIC Beta", AFM["B"])
    cast.C = business(cast.firm2, "SYNTHETIC Gamma", AFM["C"])
    plan = [  # label, firm role, [(business, role, rights)]
        ("admin", ("firm", "admin"), [("A", "admin", ALL), ("B", "admin", ALL)]),
        ("clerk", ("firm", "staff"), [("A", "staff", NO_PAYROLL)]),
        ("owner_a", None, [("A", "owner", ALL)]),
        ("rep", None, [("A", "representative", NO_PAYROLL)]),
        ("helper", None, [("A", "helper", ["documents", "messages"])]),
        ("owner_b", None, [("B", "owner", ALL)]),
        ("admin2", ("firm2", "admin"), [("C", "admin", ALL)]),
        ("owner_c", None, [("C", "owner", ALL)]),
    ]
    cast.members = {}
    for label, office, places in plan:
        who = person(label)
        if office:
            staff(getattr(cast, office[0]), who, office[1])
        dev, key = device(who, f"{label} phone")
        cast.people[label], cast.devices[label], cast.keys[label] = who, dev, key
        setattr(cast, label, who)
        for name, role, rights in places:
            biz = getattr(cast, name)
            cast.members[(label, name)] = member(biz, who, role, rights)
            if not office:  # client members came through a link, as in the app
                spent_link(biz, who, role, rights, dev)
    cast.publisher, cast.publisher_token = service_key([cast.A.id], ["publish:write"])
    cast.worker, cast.worker_token = service_key([cast.A.id], ["worker:claim"], hours=30 * 24)
    cast.mydata, cast.mydata_token = service_key([cast.A.id], ["numbers:write"])
    cast.calendar, cast.calendar_token = service_key([cast.A.id], ["obligations:write"])
    cast.archive, cast.archive_token = service_key([cast.A.id], ["relay:archive"])  # the office archive
    return cast
