"""Audited GDPR article 16 rectification of a person's name or email address.

    python manage.py update_person --email old@example.com --new-email new@example.com \
        --business <business id> --reason "GDPR Art. 16 request 2026-11-22"

Staff-operated on purpose: identity is verified first. Updates the Person row inside a
transaction and appends a `person.corrected` audit event (recording only the changed field names and request reason,
never plaintext personal data) to each affected business's audit chain. Refuses the office assistant account and
refuses any email collision."""

import json
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from core.errors import DomainError
from core.tenancy import tenant_context
from core.validation import email_address, text


class Command(BaseCommand):
    help = "Audited correction of a person's name or email address (GDPR article 16)."

    def add_arguments(self, parser):
        parser.add_argument("--email", required=True, help="Current registered email address.")
        parser.add_argument("--new-email", help="Corrected email address.")
        parser.add_argument("--first-name", help="Corrected first name.")
        parser.add_argument("--last-name", help="Corrected last name.")
        parser.add_argument("--reason", required=True, help="Request reference or reason (stored in audit).")
        parser.add_argument(
            "--business",
            action="append",
            default=[],
            help="Business UUID whose audit chain records the correction (repeatable).",
        )
        parser.add_argument(
            "--all-businesses",
            action="store_true",
            help="Discover every business where this person has a membership or invitation (worker role only).",
        )
        parser.add_argument(
            "--dry-run", action="store_true", help="Validate and report changes without writing."
        )

    def handle(self, *args, **options):
        from apps.accounts.models import Invitation, Person
        from apps.audit.services import lock_audit_chain, record
        from apps.businesses.models import Membership
        from core.directory import all_business_ids

        person = Person.objects.filter(email__iexact=options["email"].strip()).first()
        if not person:
            raise CommandError("No person with that email.")
        if person.agent:
            raise CommandError("Cannot edit the office assistant account.")
        try:
            reason = text(options["reason"], 200, "invalid_reason").strip()
        except DomainError as exc:
            raise CommandError(str(exc)) from None
        if not reason:
            raise CommandError("A non-empty --reason is required.")

        updates = {}
        if options["new_email"] is not None:
            try:
                new_email = email_address(options["new_email"])
            except DomainError as exc:
                raise CommandError(f"Invalid --new-email: {exc.code}") from None
            if new_email != person.email.lower():
                if Person.objects.filter(email__iexact=new_email).exclude(pk=person.pk).exists():
                    raise CommandError("Another person already uses that email address.")
                updates["email"] = new_email
        if options["first_name"] is not None:
            try:
                first_name = text(options["first_name"], 150, "invalid_first_name").strip()
            except DomainError as exc:
                raise CommandError(str(exc)) from None
            if first_name != person.first_name:
                updates["first_name"] = first_name
        if options["last_name"] is not None:
            try:
                last_name = text(options["last_name"], 150, "invalid_last_name").strip()
            except DomainError as exc:
                raise CommandError(str(exc)) from None
            if last_name != person.last_name:
                updates["last_name"] = last_name

        if not updates:
            raise CommandError("No changes requested (values match current record).")

        if options["all_businesses"] and options["business"]:
            raise CommandError("Use either --business or --all-businesses, not both.")
        if not options["all_businesses"] and not options["business"]:
            raise CommandError("Specify at least one --business (or --all-businesses as techmerion_worker).")

        candidates = (
            all_business_ids() if options["all_businesses"] else list(dict.fromkeys(options["business"]))
        )
        target_businesses = []
        for bid in candidates:
            with tenant_context(bid):
                linked = (
                    Membership.objects.filter(person=person).exists()
                    or Invitation.objects.filter(person=person, business_id=bid).exists()
                )
            if linked:
                target_businesses.append(str(bid))
            elif not options["all_businesses"]:
                raise CommandError(f"Person has no membership or invitation in business {bid}.")
        if not target_businesses:
            raise CommandError("No business found for this person to record the audit entry.")

        changed = sorted(updates)
        if options["dry_run"]:
            self.stdout.write(
                json.dumps(
                    {
                        "dry_run": True,
                        "person_id": person.pk,
                        "changed_fields": changed,
                        "businesses": target_businesses,
                    }
                )
            )
            return

        with transaction.atomic():
            locked = Person.objects.select_for_update().get(pk=person.pk)
            if (
                "email" in updates
                and Person.objects.filter(email__iexact=updates["email"]).exclude(pk=locked.pk).exists()
            ):
                raise CommandError("Another person already uses that email address.")
            for field, value in updates.items():
                setattr(locked, field, value)
            locked.save(update_fields=changed)
            for bid in sorted(target_businesses):
                with tenant_context(bid):
                    lock_audit_chain()
                    record(
                        "person.corrected",
                        str(person.pk),
                        None,
                        {"fields": changed, "reason": reason},
                        "system",
                    )

        self.stdout.write(
            json.dumps(
                {
                    "dry_run": False,
                    "person_id": person.pk,
                    "changed_fields": changed,
                    "businesses": target_businesses,
                }
            )
        )
