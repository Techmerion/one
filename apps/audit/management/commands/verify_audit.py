"""Verify every active business's append-only audit hash chain. Runs as techmerion_worker (service directory).
Prints one JSON line per business (id, valid, events checked, head hash); exit status 2 if any chain is broken.
Record the printed heads somewhere outside this database: a later run must extend them, never replace them."""

import json
from django.core.management.base import BaseCommand
from core.tenancy import tenant_context


class Command(BaseCommand):
    help = "Verify the audit hash chain of every active business. Exit 2 on any break."

    def add_arguments(self, parser):
        parser.add_argument("--business", action="append", help="only these business ids")

    def handle(self, *args, **options):
        from core.directory import active_business_ids
        from apps.audit.services import verify_chain

        broken = 0
        for bid in options["business"] or active_business_ids():
            with tenant_context(bid):
                result = verify_chain()
            broken += not result["valid"]
            self.stdout.write(json.dumps({"business": str(bid), **result}, sort_keys=True))
        if broken:
            raise SystemExit(2)
