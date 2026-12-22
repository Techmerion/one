"""Delivery adapters (email and web push), with ONE outcome contract (docs/integrations/CONTRACTS.md):

  sent      the provider accepted it (NOT delivered, NOT read: no provider reports back)
  failed    certainly not accepted (could not connect, 429, 500/503): retried later with backoff
  unknown   maybe accepted (timeout after the request went out, 502/504, 2xx without an id): never resent
            automatically; an office alert asks a person to decide (apps/businesses/services.py)
  blocked   refused for good (bad request, auth/config error, invalid or expired destination): not retried

Adapters raise only Unconfigured. The tests run THIS code with the network replaced under it: a scripted mail server
under Django's SMTP backend and a scripted push service (tests/rules/test_job.py)."""

import json
import smtplib
import socket
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone as dt_timezone
from email.utils import parsedate_to_datetime, parseaddr
from django.conf import settings
from django.core.mail import EmailMessage, get_connection
from core.errors import DomainError
from core.net import trusted_push_endpoint

RETRY_AFTER_CAP = 6 * 3600


@dataclass(frozen=True)
class DeliveryResult:
    status: str
    provider_id: str = ""
    error_code: str = ""
    retry_after: int = 0  # seconds the provider asked us to wait (Retry-After), 0 when it said nothing


class Unconfigured(DomainError):
    def __init__(self, code="channel_unconfigured"):
        super().__init__(code, status=503)


def retry_after(response):
    """Retry-After as seconds (delta or HTTP-date), capped; 0 when absent or unreadable."""
    value = (response.headers.get("Retry-After") or "").strip()
    if not value:
        return 0
    try:
        seconds = (
            int(value)
            if value.isdigit()
            else (parsedate_to_datetime(value) - datetime.now(dt_timezone.utc)).total_seconds()
        )
    except (TypeError, ValueError, OverflowError):
        return 0
    return max(0, min(int(seconds), RETRY_AFTER_CAP))


def classify_response(response, expired_codes=()):
    """Map an HTTP answer that is NOT a success to the outcome contract."""
    code = response.status_code
    if code in expired_codes:
        return DeliveryResult("blocked", error_code="destination_expired")
    if code in (502, 504):
        # A gateway's answer, not the service's: it may have taken the message before.
        return DeliveryResult("unknown", error_code="gateway_timeout" if code == 504 else "bad_gateway")
    if code == 429 or code >= 500:
        return DeliveryResult("failed", error_code=f"http_{code}", retry_after=retry_after(response))
    return DeliveryResult("blocked", error_code=f"http_{code}")


# --- Email -------------------------------------------------------------------------------------------------


def _smtp_refusal(code, final="smtp_refused"):
    """An explicit SMTP refusal: 4xx is temporary (retry later), anything else is final. `final` names whose matter
    a final one is: the relay refusing us (`smtp_refused`, the server's) or this one address
    (`smtp_recipient_refused`, the office's: ops_report.OFFICE_DECISIONS)."""
    if 400 <= int(code or 0) < 500:
        return DeliveryResult("failed", error_code=f"smtp_{code}")
    return DeliveryResult("blocked", error_code=final)


# Fixed, like every notice (NOTICE-01): phishing is the most likely attack on an office's clients (IRS IR-2026-85).
EMAIL_FOOTER = (
    "\n\n—\nΤο γραφείο δεν σας ζητά ποτέ με email κωδικούς TaxisNet, κωδικούς επιβεβαίωσης ή πληρωμή σε "
    "νέο IBAN, και δεν σας στέλνει συνδέσμους σύνδεσης. Αν λάβετε κάτι τέτοιο, καλέστε το γραφείο."
)


RESERVED_DOMAINS = (
    "test",
    "invalid",
    "localhost",
    "example",
    "example.com",
    "example.net",
    "example.org",
    "local",
    "internal",
    "home.arpa",
)


def reserved_email_destination(address):
    """Reserved example/test namespaces, and names that exist only inside a private network, must never reach an
    external mail relay. Compared as the relay would read the name: fullwidth letters fold to plain ones on the wire
    (`foo.ｔｅｓｔ` is `foo.test`)."""
    mailbox = parseaddr(address)[1]
    domain = unicodedata.normalize("NFKC", mailbox.rpartition("@")[2]).lower().rstrip(".")
    return any(domain == suffix or domain.endswith("." + suffix) for suffix in RESERVED_DOMAINS)


def never_mailed(address):
    """Real mail is on and the address is in a reserved test namespace: nobody has a mailbox there, so email is not
    one of that person's channels. `services.notify` makes no email notice for it; `send_mail` still refuses one."""
    return (
        settings.EMAIL_BACKEND == "django.core.mail.backends.smtp.EmailBackend"
        and reserved_email_destination(address)
    )


def send_email(address, text, notification_id, expires=None):
    """`notification_id` is the delivery key: "<notification>" or "<notification>.g<generation>" after a resend."""
    return send_mail(
        address, "Τεκμήριον — Απαιτείται ενέργεια", text + EMAIL_FOOTER, notification_id, expires
    )


def send_mail(address, subject, body, key, expires=None):
    """One email, by the outcome contract above; `key` makes its Message-ID. Notices add their fixed footer first; the
    invitation email (apps/accounts/invitation_mail.py) carries its own safety lines. A notice no longer true at
    `expires` (a deadline's) is not sent once connecting took it past then."""
    if never_mailed(address):
        return DeliveryResult("blocked", error_code="reserved_email_destination")
    domain = settings.EMAIL_MESSAGE_ID_DOMAIN
    connection = get_connection(timeout=settings.EMAIL_TIMEOUT)
    message = EmailMessage(
        subject, body, to=[address], headers={"Message-ID": f"<{key}@{domain}>"}, connection=connection
    )
    if settings.EMAIL_BACKEND != "django.core.mail.backends.smtp.EmailBackend":
        # Development mail is inspectable but never claimed as sent to a real person.
        message.send()
        return DeliveryResult("blocked", "local-mail", "email_not_configured")
    # Two phases, because only the second can leave the outcome open. Connecting, TLS and login send nothing.
    try:
        connection.open()
    except (smtplib.SMTPAuthenticationError, smtplib.SMTPNotSupportedError):
        return DeliveryResult("blocked", error_code="smtp_refused")
    except (smtplib.SMTPException, OSError):  # refused, DNS failure, connect timeout, TLS failure
        return DeliveryResult("failed", error_code="smtp_connect_failed")
    if expires and datetime.now(dt_timezone.utc) >= expires:
        try:
            connection.close()  # nothing has left yet, whatever closing says
        except Exception:
            pass
        return DeliveryResult("blocked", error_code="expired_before_send")
    try:
        message.send()
    except smtplib.SMTPRecipientsRefused as exc:
        codes = [code for code, _ in exc.recipients.values()]
        # Refused at RCPT: this address, not our sender or our login.
        return _smtp_refusal(
            min(codes) if codes and all(400 <= c < 500 for c in codes) else 550,
            final="smtp_recipient_refused",
        )
    except (smtplib.SMTPSenderRefused, smtplib.SMTPDataError) as exc:
        # The server answered the envelope or DATA with a refusal code: it did not take the message.
        return _smtp_refusal(exc.smtp_code)
    except (smtplib.SMTPServerDisconnected, socket.timeout, TimeoutError, OSError, smtplib.SMTPException):
        # Lost during or after DATA: the server may have queued it. Message-ID alone is not idempotence.
        return DeliveryResult("unknown", error_code="smtp_outcome_unknown")
    finally:
        try:
            connection.close()
        except Exception:
            pass
    return DeliveryResult("sent", key)


# --- Push --------------------------------------------------------------------------------------------------


def send_webpush(destination, text, path, notification_id, expires=None):
    if not settings.WEBPUSH_PRIVATE_KEY or not trusted_push_endpoint(destination.get("endpoint", "")):
        raise Unconfigured("webpush_unconfigured_or_invalid")
    from . import webpush

    # Kept a day for a phone that is off; the default 0 dropped it. A deadline's notice no longer than it is
    # true: the push service drops it then, and a phone that gets it later shows no stale count of days.
    ttl, data = 86400, {"title": "Τεκμήριον", "body": text, "path": path}
    if expires:
        ttl = max(60, min(ttl, int((expires - datetime.now(dt_timezone.utc)).total_seconds())))
        data["expires"] = int(expires.timestamp() * 1000)
    try:
        response = webpush.push(
            subscription=destination,
            data=json.dumps(data),
            ttl=ttl,
            timeout=20,
            private_key=settings.WEBPUSH_PRIVATE_KEY,
            subject=settings.WEBPUSH_SUBJECT,
        )
    except Exception:
        return DeliveryResult("unknown", error_code="push_transport_error")
    if response.status_code > 202:
        return classify_response(response, expired_codes=(404, 410))
    return DeliveryResult("sent", str(response.headers.get("Location", notification_id)))


def delivery_key(notification_id: str, generation: int = 1) -> str:
    """One key per logical delivery: the first is the notification id itself, a resend appends its generation."""
    return str(notification_id) if int(generation) <= 1 else f"{notification_id}.g{int(generation)}"


# An email carries no link: the safety notice promises that the only link the office sends is a device's activation
# link, announced first. A real notice with a link taught people to click one, and a copy needs only that link swapped.
# Push opens the app's own page, and the in-app list links inside the app.
EMAIL_OPEN_APP = (
    "\n\nΑνοίξτε την εφαρμογή Τεκμήριον όπως κάθε φορά, από το εικονίδιο ή τη σελίδα που έχετε αποθηκεύσει."
)


def send(
    channel: str, destination, text: str, path: str, notification_id: str, generation: int = 1, expires=None
) -> DeliveryResult:
    key = delivery_key(notification_id, generation)
    if channel == "inapp":
        return DeliveryResult("delivered", notification_id)
    if channel == "email":
        return send_email(destination, text + EMAIL_OPEN_APP, key, expires)
    if channel == "webpush":
        return send_webpush(destination, text, path, key, expires)
    raise Unconfigured()
