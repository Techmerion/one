"""The demo's made-up office (docker-compose.yml): one firm, two clients, and enough in them to look around. Every
name, tax number, amount and code is invented. The first run fills it; each run prints fresh one-time sign-in links,
since a link opens once and lasts a day. No device is made ready and no sign-in is skipped: a link is opened and a
PIN chosen, as anyone does."""

import secrets
import uuid
from datetime import timedelta
from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone
from core.crypto import digest, token_digest
from core.policy import RIGHTS
from core.tenancy import tenant_context

FIRM = uuid.UUID("dddddddd-dddd-4ddd-8ddd-dddddddddddd")
CAFE, SHOP = (uuid.UUID(f"{n}0000000-0000-4000-8000-000000000000") for n in (1, 2))
OFFICE = "office@example.test"
CLIENTS = [
    (CAFE, "ΔΕΙΓΜΑ Καφέ Ο.Ε.", "000000012", ["56.30"], "cafe@example.test"),
    (SHOP, "ΔΕΙΓΜΑ Εμπορική Α.Ε.", "000000024", ["47.19"], "shop@example.test"),
]
RF = "RF33DEMO0001"  # a valid check over a reference that is no one's


def months(today, count):
    """The last `count` months that have ended, oldest first."""
    year, month = today.year, today.month
    out = []
    for _ in range(count):
        year, month = (year - 1, 12) if month == 1 else (year, month - 1)
        out.append(f"{year}-{month:02d}")
    return out[::-1]


class Command(BaseCommand):
    help = "Fill the demo with a made-up office and print its one-time sign-in links (never in production)."

    def handle(self, *args, **options):
        if settings.MODE not in {"local", "test"}:
            raise CommandError("The demo's data is never written in production")
        from apps.businesses.models import Business, Firm, FirmStaff
        from apps.businesses.services import _person

        firm, _ = Firm.objects.get_or_create(id=FIRM, defaults={"name": "ΔΕΙΓΜΑ Λογιστικό Γραφείο"})
        office = _person(OFFICE)
        FirmStaff.objects.get_or_create(firm=firm, person=office, defaults={"role": "admin"})
        for business_id, name, afm, kads, email in CLIENTS:
            with tenant_context(business_id, office.pk):
                if not Business.objects.filter(id=business_id).exists():
                    self.fill(firm, office, business_id, name, afm, kads, _person(email))
        links = [("Το γραφείο", CAFE, OFFICE)] + [(name, b, email) for b, name, _a, _k, email in CLIENTS]
        self.stdout.write("\n=== Demo: made-up data only ===")
        self.stdout.write("Open each link in its own browser profile or private window, and choose a PIN.\n")
        for title, business_id, email in links:
            self.stdout.write(f"{title}\n  {self.link(business_id, office, _person(email))}")
        self.stdout.write(
            "\nEach link opens once and lasts 24 hours. For new ones: docker compose up welcome\n"
        )

    def fill(self, firm, office, business_id, name, afm, kads, owner):
        from apps.audit.services import lock_audit_chain
        from apps.businesses.models import Business, BusinessSettings, Membership
        from apps.messaging.services import post_message
        from apps.numbers.services import save_month
        from apps.obligations.document_requests import ask
        from apps.obligations.services import create_obligation
        from apps.publishing.services import submit

        Business.objects.create(id=business_id, firm=firm, name=name, afm=afm, kads=kads)
        lock_audit_chain()
        BusinessSettings.objects.create(channels=["inapp", "email"])
        Membership.objects.create(person=office, role="admin", rights=sorted(RIGHTS))
        Membership.objects.create(person=owner, role="owner", rights=sorted(RIGHTS))

        today = timezone.localdate()
        ended = months(today, 12 if business_id == CAFE else 3)
        for n, month in enumerate(ended):
            income, expenses = 14200 + 610 * (n * 5 % 7), 9800 + 430 * (n * 3 % 5)
            vat = {"income_vat": income * 24 // 100, "expenses_vat": expenses * 24 // 100}
            save_month(
                {
                    "month": month,
                    "income": str(income),
                    "expenses": str(expenses),
                    "vat": str(vat["income_vat"] - vat["expenses_vat"]),
                    **{key: str(value) for key, value in vat.items()},
                },
                office,
            )
        if business_id != CAFE:
            return  # the second client shows how little a new one starts with
        create_obligation(
            {
                "category": "vat",
                "title": "ΦΠΑ μήνα (δείγμα)",
                "due_date": f"{today + timedelta(days=9)}",
                "amount": "1240,50",
                "code": RF,
            },
            office,
        )
        create_obligation(
            {
                "title": "Υπογραφή σύμβασης (δείγμα)",
                "action_text": "Διαβάστε τη σύμβαση και στείλτε μας την υπογεγραμμένη σελίδα.",
                "due_date": f"{today + timedelta(days=16)}",
            },
            office,
        )
        ask(
            {
                "lines": ["Κινήσεις τράπεζας", "Τιμολόγια εξόδων"],
                "period": ended[-1],
                "due_date": f"{today + timedelta(days=5)}",
            },
            office,
        )
        question = post_message(
            owner, "Καλημέρα! Μπορώ να περάσω στα έξοδα τον νέο εξοπλισμό του καταστήματος;"
        )
        post_message(
            office,
            "Καλημέρα σας. Στείλτε μας το τιμολόγιο από τα Έγγραφα και θα σας απαντήσουμε για τη συγκεκριμένη αγορά.",
            reply_to_id=question.id,
        )
        # A report on its way in: the files worker checks it and, with no AI, it waits for the office to read and
        # publish it. That step is the demo's to try.
        raw = (
            '<!doctype html><html lang="el"><head><meta charset="utf-8"><title>Μηνιαία εικόνα</title></head><body>'
            f"<h1>Μηνιαία εικόνα {ended[-1]}</h1><p>{name}, ΑΦΜ {afm}, περίοδος {ended[-1]}</p>"
            "<p>ΔΕΙΓΜΑ: όλα τα στοιχεία είναι επινοημένα.</p></body></html>"
        ).encode()
        filename = f"{afm}_{ended[-1]}_report.html"
        submit(
            SimpleUploadedFile(filename, raw, "text/html"),
            {
                "title": f"Μηνιαία εικόνα {ended[-1]}",
                "source_ref": "demo-monthly",
                "period": ended[-1],
                "afm": afm,
                "sha256": digest(raw),
                "idempotency_key": f"demo-{ended[-1]}",
            },
            office,
            "staff",
        )

    def link(self, business_id, office, person):
        from apps.accounts.models import Device, Invitation
        from apps.accounts.services import activation_url
        from apps.businesses.models import Membership

        with tenant_context(business_id, office.pk):
            member = Membership.objects.get(person=person, active=True)
            token = secrets.token_urlsafe(32)
            invitation = Invitation.objects.create(
                business_id=business_id,
                person=person,
                token_hash=token_digest(settings.TOKEN_PEPPER, token, "invite"),
                role=member.role,
                rights=sorted(member.rights),
                expires_at=timezone.now() + timedelta(days=1),
                # A person holds two devices at most: after the first, a new link takes the place of the old ones.
                replaces_devices=Device.objects.filter(person=person, revoked_at__isnull=True).exists(),
            )
        return activation_url(invitation, token)
