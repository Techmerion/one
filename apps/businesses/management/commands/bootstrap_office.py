"""One-time production start: the firm, its own business space and the first firm administrator's invitation.

    python manage.py bootstrap_office --firm "<firm name>" --business "<office business name>" --afm <9 digits>
                                      --email <admin email>

The administrator then activates like everyone else (the one-time link, then a PIN on that device): nothing here
creates a device, a password or a session. Refuses once any firm exists. Recovery (an administrator who lost every
device) is `--recover --email ...`: a fresh invitation for an ACTIVE admin of the existing firm, to the
firm's own business, recorded in that business's audit chain and the firm's event log. The link is printed once
and never stored (only its hash)."""

import secrets
import uuid
from datetime import timedelta
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction
from django.utils import timezone
from core.crypto import token_digest
from core.errors import DomainError
from core.policy import RIGHTS
from core.tenancy import tenant_context
from core.validation import afm as check_afm, email_address

INVITATION_HOURS = 24
BOOTSTRAP_LOCK = 7_314_001  # pg advisory lock key, this command only


def existing_firms():
    from apps.businesses.models import Firm

    return list(Firm.objects.order_by("created_at")[:2])


class Command(BaseCommand):
    help = "Create the firm and invite its first administrator (once), or re-invite an administrator (--recover)."

    def add_arguments(self, parser):
        parser.add_argument("--firm", default="")
        parser.add_argument("--business", default="")
        parser.add_argument("--afm", default="")
        parser.add_argument("--email", required=True)
        parser.add_argument("--recover", action="store_true")

    def handle(self, *args, **opt):
        from apps.accounts.models import Invitation
        from apps.audit.services import record
        from apps.businesses.models import Business, BusinessSettings, Firm, FirmEvent, FirmStaff, Membership
        from apps.businesses.services import _person
        from django.core.exceptions import ValidationError

        try:
            email = email_address(opt["email"])
        except (DomainError, ValidationError):
            raise CommandError("Invalid contact: a valid email is required")
        with transaction.atomic():
            with connection.cursor() as cursor:  # serialise two operators running this at once
                cursor.execute("SELECT pg_advisory_xact_lock(%s)", [BOOTSTRAP_LOCK])
            firms = existing_firms()
            if opt["recover"]:
                if len(firms) != 1:
                    raise CommandError("Recovery needs exactly one existing firm")
                firm = firms[0]
                person = _person(email)
                if not FirmStaff.objects.filter(firm=firm, person=person, role="admin", active=True).exists():
                    raise CommandError("Recovery is only for an active administrator of this firm")
                business_id = (
                    FirmEvent.objects.filter(firm=firm, action="office.bootstrapped")
                    .values_list("subject", flat=True)
                    .first()
                )
                if not business_id:
                    raise CommandError(
                        "The firm's own business is unknown (it was not created by bootstrap_office)"
                    )
                action = "office.admin_recovery_invited"
            else:
                if firms:
                    raise CommandError(
                        "A firm already exists: bootstrap runs once (use --recover for a lost admin)"
                    )
                if not opt["firm"] or not opt["business"]:
                    raise CommandError("--firm and --business are required")
                try:
                    check_afm(opt["afm"])
                except DomainError:
                    raise CommandError("Invalid AFM")
                firm = Firm.objects.create(name=opt["firm"][:180])
                person = _person(email)
                FirmStaff.objects.create(firm=firm, person=person, role="admin")
                business_id = str(uuid.uuid4())
                action = "office.bootstrapped"
            with tenant_context(business_id, person.pk):
                role, rights = "admin", sorted(RIGHTS)
                if action == "office.bootstrapped":
                    Business.objects.create(
                        id=business_id, firm=firm, name=opt["business"][:180], afm=opt["afm"]
                    )
                    BusinessSettings.objects.create(channels=["inapp", "email"])
                    Membership.objects.create(person=person, role=role, rights=rights)
                else:  # activation must find the membership as it is now
                    current = Membership.objects.filter(person=person, active=True).first()
                    if current:
                        role, rights = current.role, sorted(current.rights)
                token = secrets.token_urlsafe(32)
                invitation = Invitation.objects.create(
                    business_id=business_id,
                    person=person,
                    token_hash=token_digest(settings.TOKEN_PEPPER, token, "invite"),
                    role=role,
                    rights=rights,
                    expires_at=timezone.now() + timedelta(hours=INVITATION_HOURS),
                    replaces_devices=action == "office.admin_recovery_invited",
                )  # recovery: the old devices are lost
                record(action, invitation.id, None, {"firm": str(firm.id)}, "operator")
            FirmEvent.objects.create(firm=firm, actor=person, action=action, subject=str(business_id))
        self.stdout.write(f"{action}: firm {firm.id}, business {business_id}")
        self.stdout.write(f"Invitation for {email}, valid {INVITATION_HOURS} h, shown once:")
        from apps.accounts.services import activation_url

        self.stdout.write(activation_url(invitation, token))
