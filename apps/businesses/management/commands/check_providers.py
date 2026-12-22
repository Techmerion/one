"""Probe every configured outside service with synthetic data: the first command to run after connecting servers.

Each line is PASS, FAIL or SKIP (not configured). Nothing reaches a real person unless an explicit --send-* flag
names a synthetic test address you control. Exit status 1 if anything configured fails.

A PASS says exactly what was proven: CONFIGURED (settings and keys are valid locally), CONNECTED (the provider
answered an authenticated request) or ACCEPTED (the provider took a message; that is not delivery). Anything that
cannot be proven either way is a FAIL, never a PASS."""

import base64
import io
import re
import secrets
import smtplib
import ssl
from datetime import datetime, timedelta, timezone
from django.conf import settings
from django.core.files.base import ContentFile
from django.core.management.base import BaseCommand, CommandError


CLAMAV_MAX_DEFINITION_AGE = timedelta(days=2)


def definitions_date(version):
    """ClamAV answers VERSION as "ClamAV 1.4.1/27430/Mon Oct 13 08:00:00 2026": the last part dates the signatures."""
    parts = str(version).split("/")
    if len(parts) < 3:
        return None
    try:
        return datetime.strptime(re.sub(r"\s+", " ", parts[2].strip()), "%a %b %d %H:%M:%S %Y").replace(
            tzinfo=timezone.utc
        )
    except ValueError:
        return None


def _eicar():
    # The standard antivirus test string, assembled at run time so this source file is not itself flagged.
    return base64.b64decode(
        "WDVPIVAlQEFQWzRcUFpYNTQoUF4pN0NDKTd9JEVJQ0FSLVNUQU5EQVJELUFOVElWSVJVUy1URVNULUZJTEUhJEgrSCo="
    )


def s3_anonymous_refusals(key):
    """Unsigned requests for an object that EXISTS (the probe just wrote it), addressed exactly as the storage client
    resolves the bucket (same endpoint, region and addressing style), plus every configured public alias. Only an
    explicit 401/403 counts: a 404 on a guessed path proves nothing. Returns "" or the failure."""
    import boto3
    import httpx
    from botocore import UNSIGNED
    from botocore.config import Config
    from botocore.exceptions import BotoCoreError, ClientError

    anonymous = boto3.client(
        "s3",
        endpoint_url=settings.S3_ENDPOINT,
        region_name=settings.S3_REGION,
        config=Config(
            signature_version=UNSIGNED,
            connect_timeout=5,
            read_timeout=10,
            retries={"max_attempts": 1},
            s3={"addressing_style": settings.S3_ADDRESSING_STYLE},
        ),
    )
    probes = {
        "head object": lambda: anonymous.head_object(Bucket=settings.S3_BUCKET, Key=key),
        "get object": lambda: anonymous.get_object(Bucket=settings.S3_BUCKET, Key=key),
        "list bucket": lambda: anonymous.list_objects_v2(Bucket=settings.S3_BUCKET, MaxKeys=1),
    }
    for name, probe in probes.items():
        try:
            probe()
            return f"PUBLIC: anonymous {name} succeeded"
        except ClientError as exc:
            code = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            if code not in {401, 403}:
                return f"privacy inconclusive: anonymous {name} answered HTTP {code}, expected 401/403"
        except BotoCoreError as exc:
            return f"privacy inconclusive: anonymous {name} got no answer ({type(exc).__name__})"
    for base in settings.S3_PUBLIC_ALIASES:
        try:
            code = httpx.get(f"{base}/{key}", timeout=10, follow_redirects=False, trust_env=False).status_code
        except httpx.HTTPError:
            return "privacy inconclusive: a public alias did not answer"
        if code not in {401, 403}:
            return f"privacy inconclusive: public alias answered HTTP {code}, expected 401/403"
    return ""


class Command(BaseCommand):
    help = "Probe storage, ClamAV, SMTP and web push configuration with synthetic data."

    def add_arguments(self, parser):
        parser.add_argument(
            "--send-email", metavar="ADDRESS", help="also send one synthetic email to this address"
        )

    def handle(self, *args, **options):
        results = []
        for name, check in [
            ("storage", self.storage),
            ("clamav", self.clamav),
            ("smtp", lambda: self.smtp(options)),
            ("webpush", self.webpush),
        ]:
            try:
                outcome = check() or ("PASS", "")
            except Exception as exc:  # report, never print secrets or payloads
                outcome = (
                    "FAIL",
                    type(exc).__name__
                    + (": " + str(getattr(exc, "code", "")) if getattr(exc, "code", "") else ""),
                )
            results.append((name, *outcome))
            self.stdout.write(f"{outcome[0]:4}  {name:8}  {outcome[1]}")
        if any(status == "FAIL" for _, status, _ in results):
            raise CommandError("At least one configured provider failed")

    def storage(self):
        from django.core.files.storage import storages
        from core.runtime import crypto

        storage = storages["default"]
        key = f"probe/{secrets.token_hex(16)}"
        raw = secrets.token_bytes(64)
        sealed = crypto().seal(raw, "probe", "probe", key)
        saved = storage.save(key, ContentFile(sealed))
        try:
            if saved != key:
                return ("FAIL", "storage renamed the object key")
            with storage.open(saved, "rb") as stream:
                if crypto().open(stream.read(), "probe", "probe", key) != raw:
                    return ("FAIL", "round trip mismatch")
            if settings.PRIVATE_STORAGE == "s3":
                refused = s3_anonymous_refusals(saved)
                if refused:
                    return ("FAIL", refused)
        finally:
            storage.delete(saved)
        return (
            "PASS",
            settings.PRIVATE_STORAGE
            + " write/read/delete"
            + (", not public" if settings.PRIVATE_STORAGE == "s3" else ""),
        )

    def clamav(self):
        if not settings.CLAMAV_HOST:
            return ("SKIP", "CLAMAV_HOST not set")
        from apps.documents import clamav

        scanner = clamav.Scanner(host=settings.CLAMAV_HOST, port=settings.CLAMAV_PORT, timeout=30)
        if scanner.ping() != "PONG":
            return ("FAIL", "no PONG")
        if scanner.instream(io.BytesIO(b"SYNTHETIC clean probe"))["stream"][0] != "OK":
            return ("FAIL", "clean probe not OK")
        if scanner.instream(io.BytesIO(_eicar()))["stream"][0] != "FOUND":
            return ("FAIL", "EICAR test file not detected")
        version = scanner.version()
        dated = definitions_date(version)
        if not dated:
            return ("FAIL", "cannot read the signature date from VERSION")
        age = datetime.now(timezone.utc) - dated
        if age > CLAMAV_MAX_DEFINITION_AGE:
            return ("FAIL", f"signatures are {age.days} days old (freshclam not updating)")
        return (
            "PASS",
            "CONNECTED: PONG, clean OK, EICAR found, signatures "
            + dated.date().isoformat()
            + "; "
            + version.split("/")[0],
        )

    def smtp(self, options):
        if settings.EMAIL_BACKEND != "django.core.mail.backends.smtp.EmailBackend" or not settings.EMAIL_HOST:
            return ("SKIP", "SMTP not configured")
        with smtplib.SMTP(settings.EMAIL_HOST, settings.EMAIL_PORT, timeout=settings.EMAIL_TIMEOUT) as server:
            server.ehlo()
            if settings.EMAIL_USE_TLS:
                server.starttls(context=ssl.create_default_context())
                server.ehlo()
            if settings.EMAIL_HOST_USER:
                server.login(settings.EMAIL_HOST_USER, settings.EMAIL_HOST_PASSWORD)
        if options.get("send_email"):
            from apps.notifications.channels import send_email

            result = send_email(
                options["send_email"], "SYNTHETIC Techmerion probe. No action needed.", secrets.token_hex(8)
            )
            return (
                "PASS" if result.status == "sent" else "FAIL",
                "CONNECTED; probe email "
                + (
                    "ACCEPTED by the server (not proof of delivery)"
                    if result.status == "sent"
                    else result.status
                ),
            )
        return ("PASS", "CONNECTED: connect/TLS/login (no email sent)")

    def webpush(self):
        if not settings.WEBPUSH_PRIVATE_KEY:
            return ("SKIP", "Web Push keys not set")
        if not settings.WEBPUSH_PUBLIC_KEY or not settings.WEBPUSH_SUBJECT.startswith(
            ("mailto:", "https://")
        ):
            return ("FAIL", "public key or VAPID subject missing")
        return ("PASS", "CONFIGURED: VAPID keys and subject present (a send needs a real subscription)")
