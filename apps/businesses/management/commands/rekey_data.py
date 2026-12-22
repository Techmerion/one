"""Seal stored content again under the current data key, and prove what still depends on an older one (core/rekey.py).
Run as techmerion_worker, like the sweep.

    rekey_data --all --dry-run                       counts per key id, and opens every item; changes nothing
    rekey_data --all --apply --expect-current v2     moves what is under another key to v2, then counts again
    rekey_data --business <id> ...                   the same for the businesses named (never enough to remove a key)

Without --apply nothing is written. Every run ends with the counting pass and prints one JSON line: counts, table
names and key ids, never content or a key. `old_keys_removable` is true only when every business was covered and the
counting pass opened every item and found none under another key. Exit status 0 then, 2 otherwise (also after a dry
run that finds work to do). Safe to stop and to run again: what is already under the current key is skipped."""

import json
import uuid
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = (
        "Re-encrypt stored content under the current data key (--apply), or count what each key still holds."
    )

    def add_arguments(self, parser):
        scope = parser.add_mutually_exclusive_group(required=True)
        scope.add_argument("--business", action="append", help="a business id; repeat for several")
        scope.add_argument(
            "--all", action="store_true", help="every business, the closed ones too (worker role)"
        )
        mode = parser.add_mutually_exclusive_group()
        mode.add_argument("--dry-run", action="store_true", help="count and open only; the default")
        mode.add_argument("--apply", action="store_true", help="seal again under the current key")
        parser.add_argument(
            "--expect-current", default="", help="with --apply: the key id that must be current"
        )

    def handle(self, *args, **options):
        from core import rekey
        from core.directory import all_business_ids

        apply, everything = options["apply"], options["all"]
        if apply and options["expect_current"] != settings.DATA_CURRENT_KEY:
            # A container started with the old settings would otherwise "finish" at once and say all is well.
            raise CommandError(
                "--apply needs --expect-current <the new key id>, and it must be this process's "
                "DATA_CURRENT_KEY"
            )
        businesses = (
            all_business_ids() if everything else [str(uuid.UUID(value)) for value in options["business"]]
        )
        result = {
            "mode": "apply" if apply else "dry-run",
            "scope": "all" if everything else "named",
            "businesses": len(businesses),
        }
        failed = False
        if apply:
            done = rekey.run(businesses, apply=True, everything=everything)
            result["applied"] = done.summary()
            failed = bool(done.failed)
        check = rekey.run(businesses, apply=False, everything=everything)
        result["verified"] = check.summary()
        result["old_keys_removable"] = everything and check.clean() and not failed
        self.stdout.write(json.dumps(result, sort_keys=True))
        if not check.clean() or failed:
            raise SystemExit(2)
