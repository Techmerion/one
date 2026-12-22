"""Synthetic fixtures only; no pre-activated devices and no authentication bypass."""

import uuid
import secrets
from datetime import timedelta
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone
from core.tenancy import tenant_context
from core.policy import RIGHTS
from core.crypto import token_digest
from core.runtime import encrypt_text
from apps.accounts.models import Person, Invitation
from apps.accounts.services import activation_url
from apps.businesses.models import Business, Firm, FirmStaff, Membership, BusinessSettings
from apps.obligations.models import Obligation
from apps.decisions.models import Decision


class Command(BaseCommand):
    def handle(self, *args, **options):
        if settings.MODE not in {"local", "test"}:
            raise CommandError("Synthetic seeding prohibited in production")
        firm, _ = Firm.objects.get_or_create(
            id=uuid.UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"),
            defaults={"name": "Τεκμήριον — συνθετικό γραφείο"},
        )
        staff, _ = Person.objects.get_or_create(
            email="office@example.test", defaults={"username": "synthetic-office"}
        )
        staff.set_unusable_password()
        staff.save(update_fields=["password"])
        FirmStaff.objects.get_or_create(firm=firm, person=staff, defaults={"role": "admin"})
        ids = ["11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"]
        for i, bid in enumerate(ids, 1):
            with tenant_context(bid, staff.pk):
                business, _ = Business.objects.get_or_create(
                    id=bid,
                    defaults={
                        "firm": firm,
                        "name": f"Συνθετική Επιχείρηση {i}",
                        "afm": f"{i:09d}",
                        "kads": ["62.01"],
                    },
                )
                Membership.objects.get_or_create(
                    person=staff, defaults={"role": "admin", "rights": sorted(RIGHTS)}
                )
                BusinessSettings.objects.get_or_create(
                    defaults={"channels": ["inapp", "email"], "quiet_start": 0, "quiet_end": 0}
                )
                owner, _ = Person.objects.get_or_create(
                    email=f"client{i}@example.test", defaults={"username": f"synthetic-client-{i}"}
                )
                owner.set_unusable_password()
                owner.save(update_fields=["password"])
                Membership.objects.get_or_create(
                    person=owner, defaults={"role": "owner", "rights": sorted(RIGHTS)}
                )
                for person, role in [(staff, "admin"), (owner, "owner")]:
                    token = secrets.token_urlsafe(32)
                    invite = Invitation.objects.create(
                        business_id=bid,
                        person=person,
                        token_hash=token_digest(settings.TOKEN_PEPPER, token, "invite"),
                        role=role,
                        rights=sorted(RIGHTS),
                        expires_at=timezone.now() + timedelta(days=1),
                    )
                    self.stdout.write(person.email + ": " + activation_url(invite, token))
                if not Obligation.objects.exists():
                    from apps.obligations.services import set_instructions

                    item = Obligation(
                        title="Αποστολή στοιχείων — δείγμα",
                        due_at=timezone.now() + timedelta(days=3),
                        next_reminder_at=timezone.now(),
                    )
                    item.business_id = uuid.UUID(bid)
                    set_instructions(item, "Ανεβάστε τα ζητούμενα παραστατικά στην εκκρεμότητα.")
                    item.save()
                if not Decision.objects.exists():
                    decision = Decision(title="Συνθετική πρόταση συνεργασίας")
                    decision.business_id = uuid.UUID(bid)
                    decision.proposal_enc = encrypt_text(
                        "Δοκιμαστική πρόταση χωρίς πραγματικές οικονομικές συνέπειες.",
                        "decision",
                        bid,
                        decision.id,
                    )
                    decision.save()
        self.stdout.write(
            "The sweep (run as techmerion_worker) finds these businesses itself. Publish the example through the normal scan + DGX checks."
        )
