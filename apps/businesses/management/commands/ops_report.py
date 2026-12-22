"""Operations report for an external monitor: counts and ages only, never names, AFM, contents or credentials.

Runs as techmerion_worker (it lists active businesses through the service directory, like the sweep), each
business in its own tenant context. Prints one JSON object. Exit status 2 when any threshold is crossed, so a
systemd timer (deploy/techmerion-monitor.*) or any scheduler can alert on failure. With OPS_HEARTBEAT_URL set,
a successful run with no alert also pings that URL (a dead-man's switch: silence means the report stopped).

Every run also records itself, and whether the server is well, for the public status page, and says how long ago
the sweep and the backup last finished well (core/heartbeat.py, where their limits are). A notice waiting for a
person's decision alerts here and is not the server's health (OFFICE_DECISIONS below)."""

import json
import os
from datetime import timedelta
from django.core.management.base import BaseCommand
from django.db import connection
from django.db.models import F
from django.utils import timezone
from core.heartbeat import problems
from core.tenancy import tenant_context

# Ages in minutes. Anything older than this is an alert; counts are alerts when above zero.
THRESHOLDS = {
    "queued_notification_minutes": 30,
    "quarantined_upload_minutes": 60,
    "queued_ai_job_minutes": 240,
    "expired_ai_lease_minutes": 30,
    "unfinished_device_minutes": 30,
    "queue_head_minutes": 15,
    "worker_silent_minutes": 30,
}
WORKER_CREDENTIAL_WARN_DAYS = 7
# A publication waiting for a person's review is the office's work, on its own card: not a fault.
ALERT_COUNTS = (
    "delivery_unknown",
    "delivery_undelivered",
    "publication_exception",
    "publication_stalled",
    "scan_unavailable",
    "scan_stopped",
)


# Alerts that wait for a named person of the office to decide: a notice that may not have arrived, one that was
# refused, a made-up test address on a server whose mail is real. They keep this report at exit 2, and so the
# monitor's own alert, exactly as before. They are the office's work and not the server's health, so the public status
# page does not turn on them: a client's wrong address must never read, from outside, as a server that stopped. A sweep
# that stopped raising them shows by its own heartbeat. Any other refused send stays a server matter: the relay may be
# refusing us.
OFFICE_DECISIONS = (
    "open_delivery_unknown=",
    "open_delivery_undelivered=",
    "unknown_deliveries=",
    "undelivered=",
    "blocked_sends_reserved_email_destination=",
    "blocked_sends_smtp_recipient_refused=",  # the relay refused this one address, not us
)
# The mail relay could not be reached this many times within the hour, with no email sent since: one failed try is a
# blip, two with nothing through after them is the relay (or the way to it) down. This is the server's matter and turns
# the status page. Without it an outage showed only as "undelivered" a quarter of an hour later, in the words of a
# client's wrong address, and the status page stayed at ok.
RELAY_FAILURES = 2


def server_alerts(alerts):
    """The alerts that say something about the server itself: what the public status page turns on."""
    return [alert for alert in alerts if not alert.startswith(OFFICE_DECISIONS)]


def _age_minutes(when, now):
    return int((now - when).total_seconds() // 60) if when else 0


def business_report(now):
    """Inside one tenant context: open alert counts by kind and the age of the oldest waiting item per queue."""
    from apps.ai_jobs.models import AIJob
    from apps.businesses.models import OfficeAlert
    from apps.documents.models import Document
    from apps.notifications.models import Notification, NotificationAttempt

    alerts = {}
    for kind in OfficeAlert.objects.filter(resolved_at__isnull=True).values_list("kind", flat=True):
        alerts[kind] = alerts.get(kind, 0) + 1

    def oldest(qs):
        return qs.order_by("created_at").values_list("created_at", flat=True).first()

    # Refused for good and never tried again (a relay that refuses the sender, an address it refuses), by failure
    # class: an operator looks within the hour. A push subscription that ended is ordinary and left out.
    blocked = {}
    for code in (
        NotificationAttempt.objects.filter(status="blocked", finished_at__gte=now - timedelta(hours=1))
        .exclude(error_code__in=("destination_expired", "expired_before_send"))  # Not a refusal
        .values_list("error_code", flat=True)
    ):
        blocked[code or "-"] = blocked.get(code or "-", 0) + 1
    hour = now - timedelta(hours=1)
    return {
        "mail_connect_failed_at": list(
            NotificationAttempt.objects.filter(
                status="failed", error_code="smtp_connect_failed", finished_at__gte=hour
            ).values_list("finished_at", flat=True)
        ),
        "mail_sent_at": NotificationAttempt.objects.filter(
            status="sent", notification__channel="email", finished_at__gte=hour
        )
        .order_by("-finished_at")
        .values_list("finished_at", flat=True)
        .first(),
        "blocked_sends": blocked,
        "alerts": alerts,
        "unknown_deliveries": Notification.objects.filter(status="unknown").count(),
        "undelivered": Notification.objects.filter(status="undelivered").count(),
        # Waiting since it could go: a notice held for quiet hours is not late at 9:00.
        "queued_notification_minutes": _age_minutes(
            Notification.objects.filter(
                status__in=["queued", "failed"], available_at__lte=now, attempt_count__lt=F("attempt_limit")
            )
            .order_by("available_at")
            .values_list("available_at", flat=True)
            .first(),
            now,
        ),
        # A file the scans stopped on stays quarantined for good: its open scan_stopped alert counts it instead.
        "quarantined_upload_minutes": _age_minutes(
            oldest(Document.objects.filter(scan_state="quarantined").exclude(scan_detail="scan_stopped")), now
        ),
        "queued_ai_job_minutes": _age_minutes(oldest(AIJob.objects.filter(status="queued")), now),
        # A job the worker took and never finished: reclaimed only at the next claim, so a worker that stays down left
        # it out of every count. How long since its lease ran out.
        "expired_ai_lease_minutes": _age_minutes(
            AIJob.objects.filter(status="leased", lease_until__lte=now)
            .order_by("lease_until")
            .values_list("lease_until", flat=True)
            .first(),
            now,
        ),
    }


def unfinished_device_minutes(now):
    """The oldest device work left to the sweep: a new device or a lock not yet recorded at every client of its
    person."""
    from apps.accounts.models import Device

    locks = (
        Device.objects.filter(unrecorded="device_locked")
        .order_by("revoked_at")
        .values_list("revoked_at", flat=True)
    )
    made = (
        Device.objects.exclude(unrecorded__in=("", "device_locked"))
        .order_by("created_at")
        .values_list("created_at", flat=True)
    )
    return max(_age_minutes(locks.first(), now), _age_minutes(made.first(), now))


def queue_head_minutes(now):
    """Oldest procrastinate job still waiting to start: a stopped worker shows up here first."""
    try:
        with connection.cursor() as cursor:
            # A plain defer() leaves scheduled_at NULL: the job's "deferred" event dates it.
            cursor.execute(
                "SELECT min(coalesce(j.scheduled_at, e.at)), count(*) FROM procrastinate_jobs j "
                "LEFT JOIN procrastinate_events e ON e.job_id = j.id AND e.type = 'deferred' "
                "WHERE j.status = 'todo' AND (j.scheduled_at IS NULL OR j.scheduled_at <= now())"
            )
            row = cursor.fetchone()
    except Exception:
        return None  # not readable by this role: reported as unknown, not as healthy
    if not row or not row[1]:
        return 0
    return (
        _age_minutes(row[0], now) if row[0] else None
    )  # waiting jobs without any date: unknown, not healthy


# The parts whose silence this report raises; its own is seen from outside, on the status page.
WATCHED = ("sweep", "backup", "offsite")  # offsite only once it has ever reported (core/heartbeat.py)


def heartbeat_minutes():
    """Minutes since the sweep and the backup last finished well, None for one that never reported; None for both
    when the table cannot be read: unknown, not healthy."""
    from django.db import transaction
    from core.heartbeat import read

    try:
        with transaction.atomic():
            beats = read()
    except Exception:
        return None
    return {name: beats[name][1] if name in beats else None for name in WATCHED}


def worker_status(now):
    """AI worker (`worker:claim`) credential coverage and last contact (counts/ages only, never secrets or names).
    Alerts when a live credential expires within WORKER_CREDENTIAL_WARN_DAYS, when no live credential remains after
    one existed (or a production business needs its first credential), or when a worker that has checked in goes
    silent past THRESHOLDS['worker_silent_minutes']."""
    from django.conf import settings
    from apps.accounts.models import ServiceCredential

    creds = [
        c
        for c in ServiceCredential.objects.only("scopes", "expires_at", "revoked_at", "last_seen_at")
        if "worker:claim" in (c.scopes or [])
    ]
    live = [c for c in creds if c.revoked_at is None and c.expires_at > now]
    latest_expiry = max((c.expires_at for c in live), default=None)
    latest_seen = max((c.last_seen_at for c in live if c.last_seen_at is not None), default=None)
    return {
        "ai_required": "publication_check" in getattr(settings, "AI_KINDS", ()),
        "production": settings.MODE == "production",
        "any_ever": bool(creds),
        "live": len(live),
        "expiring_hours": int((latest_expiry - now).total_seconds() // 3600) if latest_expiry else None,
        "silent_minutes": _age_minutes(latest_seen, now) if latest_seen else None,
    }


def evaluate(report):
    alerts = []
    totals = report["totals"]
    for key in (
        "queued_notification_minutes",
        "quarantined_upload_minutes",
        "queued_ai_job_minutes",
        "expired_ai_lease_minutes",
    ):
        if totals[key] > THRESHOLDS[key]:
            alerts.append(f"{key}>{THRESHOLDS[key]}")
    for kind in ALERT_COUNTS:
        if totals["alerts"].get(kind):
            alerts.append(f"open_{kind}={totals['alerts'][kind]}")
    for code, count in sorted(totals["blocked_sends"].items()):
        alerts.append(f"blocked_sends_{code}={count}")
    if totals.get("mail_connect_failures", 0) >= RELAY_FAILURES:
        alerts.append(f"mail_relay_unreachable={totals['mail_connect_failures']}")
    for key in (
        "unknown_deliveries",
        "undelivered",
    ):  # counted directly too: only the sweep raises their office
        if totals[key]:  # alerts, and the sweep may be what stopped
            alerts.append(f"{key}={totals[key]}")
    if report.get("unfinished_device_minutes", 0) > THRESHOLDS["unfinished_device_minutes"]:
        alerts.append(f"unfinished_device_minutes>{THRESHOLDS['unfinished_device_minutes']}")
    head = report["queue_head_minutes"]
    if head is None or head > THRESHOLDS["queue_head_minutes"]:
        alerts.append(
            "queue_head_unknown" if head is None else f"queue_head_minutes>{THRESHOLDS['queue_head_minutes']}"
        )
    if report["failed_businesses"]:
        alerts.append(f"report_failed_for={report['failed_businesses']}")
    if "heartbeat_minutes" in report:
        ages = report["heartbeat_minutes"]
        alerts += (
            ["heartbeats_unknown"]
            if ages is None
            else problems(
                {name: (True, minutes) for name, minutes in ages.items() if minutes is not None}, tuple(ages)
            )
        )
    worker = report.get("worker")
    if worker and worker.get("ai_required"):
        if worker["live"] == 0:
            if worker.get("any_ever"):
                alerts.append("worker_credential_expired")
            # The first credential can only be issued once there is a business to bind it to.
            elif worker.get("production") and report["businesses"] > 0:
                alerts.append("worker_credential_missing")
        else:
            hours = worker.get("expiring_hours")
            if hours is not None and hours <= WORKER_CREDENTIAL_WARN_DAYS * 24:
                alerts.append(f"worker_credential_expiring_hours={hours}")
            silent = worker.get("silent_minutes")
            if silent is not None and silent > THRESHOLDS["worker_silent_minutes"]:
                alerts.append(f"worker_silent_minutes>{THRESHOLDS['worker_silent_minutes']}")
    return alerts


class Command(BaseCommand):
    help = "Counts and ages for monitoring (no client data). Exit 2 when a threshold is crossed."

    def handle(self, *args, **options):
        from core.directory import active_business_ids

        now = timezone.now()
        totals = {
            "alerts": {},
            "blocked_sends": {},
            "unknown_deliveries": 0,
            "undelivered": 0,
            "queued_notification_minutes": 0,
            "quarantined_upload_minutes": 0,
            "queued_ai_job_minutes": 0,
            "expired_ai_lease_minutes": 0,
        }
        connect_failed, mail_sent = [], None  # across every business: they share one relay
        failed = 0
        ids = active_business_ids()
        for bid in ids:
            try:
                with tenant_context(bid):
                    one = business_report(now)
            except Exception:
                failed += 1
                continue
            for group in ("alerts", "blocked_sends"):
                for kind, count in one[group].items():
                    totals[group][kind] = totals[group].get(kind, 0) + count
            for key in ("unknown_deliveries", "undelivered"):
                totals[key] += one[key]
            connect_failed += one["mail_connect_failed_at"]
            if one["mail_sent_at"] and (mail_sent is None or one["mail_sent_at"] > mail_sent):
                mail_sent = one["mail_sent_at"]
            for key in (
                "queued_notification_minutes",
                "quarantined_upload_minutes",
                "queued_ai_job_minutes",
                "expired_ai_lease_minutes",
            ):
                totals[key] = max(totals[key], one[key])
        totals["mail_connect_failures"] = sum(
            1 for at in connect_failed if mail_sent is None or at > mail_sent
        )
        report = {
            "at": now.isoformat(),
            "businesses": len(ids),
            "failed_businesses": failed,
            "totals": totals,
            "queue_head_minutes": queue_head_minutes(now),
            "unfinished_device_minutes": unfinished_device_minutes(now),
            "heartbeat_minutes": heartbeat_minutes(),
            "worker": worker_status(now),
        }
        report["alerts"] = evaluate(report)
        self.stdout.write(json.dumps(report, sort_keys=True))
        from core.heartbeat import beat

        # The status page reads it: this run, and whether the server was well (the office's open decisions aside).
        beat("ops_report", ok=not server_alerts(report["alerts"]))
        if report["alerts"]:
            raise SystemExit(2)
        url = os.getenv("OPS_HEARTBEAT_URL", "")
        if url.startswith("https://"):
            import httpx

            try:
                httpx.get(url, timeout=10, follow_redirects=False, trust_env=False)
            except httpx.HTTPError:
                self.stderr.write("heartbeat ping failed")
