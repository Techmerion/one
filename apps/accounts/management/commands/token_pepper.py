"""Which pepper the stored token hashes are checked with, as a short fingerprint, never the value. The same fingerprint
before TOKEN_PEPPER is set, after it is set and after the Django secret is replaced proves that every device key,
activation link, office key and service credential still verifies. It reads
the settings only: no database, no network."""

import json
from django.conf import settings
from django.core.management.base import BaseCommand
from core.crypto import token_digest


class Command(BaseCommand):
    help = "Print the token pepper's fingerprint and whether it is separate from the Django secret."

    def handle(self, *args, **options):
        self.stdout.write(
            json.dumps(
                {
                    "fingerprint": token_digest(settings.TOKEN_PEPPER, "fingerprint", "pepper-fingerprint")[
                        :12
                    ],
                    "separate_from_django_secret": settings.TOKEN_PEPPER != settings.SECRET_KEY,
                }
            )
        )
