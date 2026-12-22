"""Remove financial tokens and withdrawal notes from purged receipts. Dry-run unless --apply is supplied."""

from django.core.management.base import BaseCommand
from django.db import connection

from apps.audit.services import lock_audit_chain
from apps.publishing.services import scrub_purged_checks
from core.tenancy import tenant_context


class Command(BaseCommand):
    help = __doc__

    def add_arguments(self, parser):
        scope = parser.add_mutually_exclusive_group(required=True)
        scope.add_argument(
            "--business", action="append", help="Explicit business UUID; repeat for multiple businesses"
        )
        scope.add_argument(
            "--all", action="store_true", help="All businesses, including inactive; requires worker role"
        )
        parser.add_argument(
            "--apply", action="store_true", help="Apply the cleanup; otherwise only count affected receipts"
        )

    def handle(self, *args, **options):
        businesses = options["business"]
        if options["all"]:
            with connection.cursor() as cursor:
                cursor.execute("SELECT id FROM service_business_directory() ORDER BY id")
                businesses = [row[0] for row in cursor.fetchall()]
        changed = 0
        for bid in businesses:
            with tenant_context(bid):
                if options["apply"]:
                    lock_audit_chain()
                changed += scrub_purged_checks(apply=options["apply"])
        self.stdout.write(
            f"{'Cleaned' if options['apply'] else 'Would clean'} {changed} purged publication receipts"
        )
