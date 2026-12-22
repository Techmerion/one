"""Recover durable database work per business. Business ids come from the worker-only service directory
(core/directory.py); each business is then handled in its own tenant context. Run as techmerion_worker."""

import json
import os
import time
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone
from core.tenancy import tenant_context
from core.queue import defer_reliably
from apps.audit.services import lock_audit_chain

HOUSEKEEPING_SECONDS = 3600
# What is measured in days (the 30 days, finished work's copies, purged files' objects) every ten minutes, not every
# pass: for up to 500 clients a pass is long enough already (tested at 1,000).
RETENTION_SECONDS = 600
# A pass that finished for every business pings SWEEP_HEARTBEAT_URL, at most this often: the external monitor's silence
# means the sweep stopped, or one business keeps failing (with the queues empty nothing else would show it).
HEARTBEAT_SECONDS = 300


def heartbeat(url):
    if not url.startswith("https://"):
        return False
    import httpx

    try:
        httpx.get(url, timeout=10, follow_redirects=False, trust_env=False)
    except httpx.HTTPError:
        return False
    return True


class Command(BaseCommand):
    help = "Sweep durable pending records and raise office alerts; --business limits the run to given ids."

    def add_arguments(self, p):
        p.add_argument("--business", action="append", default=[])
        p.add_argument("--loop", action="store_true")
        p.add_argument(
            "--report",
            action="store_true",
            help="Read-only retention report per business (IDs, kinds, dates and counts only; writes nothing).",
        )

    def handle(self, *args, **opt):
        if opt["report"]:
            if opt["loop"]:
                raise CommandError("--report is a one-shot read-only check; omit --loop.")
            from django.conf import settings
            from core.directory import active_business_ids
            from apps.relay.services import retention_report

            now = timezone.now()
            ids = opt["business"] or active_business_ids()
            businesses = []
            for bid in ids:
                with tenant_context(bid):
                    businesses.append(retention_report(now=now))
            payload = {
                "checked_at": now.isoformat(),
                "relay_purge": bool(settings.RELAY_PURGE),
                "totals": {
                    "businesses": len(businesses),
                    "will_remove": sum(b["counts"]["will_remove"] for b in businesses),
                    "kept_past_30_days": sum(b["counts"]["kept_past_30_days"] for b in businesses),
                },
                "businesses": businesses,
            }
            self.stdout.write(json.dumps(payload, ensure_ascii=False, indent=1))
            return
        last_housekeeping = last_retention = last_beat = None
        while True:
            failed = 0
            # Housekeeping that can wait: orphaned uploads hourly (they are only removed after six hours
            # anyway), and the upgrade backfills once when the sweep starts (every deploy restarts it).
            first = last_housekeeping is None
            housekeeping = first or time.monotonic() - last_housekeeping >= HOUSEKEEPING_SECONDS
            retention = first or time.monotonic() - last_retention >= RETENTION_SECONDS
            from core.directory import active_business_ids

            ids = opt["business"] or active_business_ids()
            try:
                from core.queue import release_stalled_jobs

                release_stalled_jobs()  # before the offers below, so a dead courier's lock does not hold them back
            except Exception as exc:
                failed += 1  # every failure withholds the heartbeat
                self.stderr.write("Stalled job release failed: " + type(exc).__name__)
            for bid in ids:
                turn = None
                try:
                    with tenant_context(bid):
                        lock_audit_chain()  # lock order rule: audit chain first (see core/http.py)
                        from apps.businesses.models import BusinessSettings
                        from apps.documents.models import Document
                        from apps.documents.tasks import scan_document
                        from apps.notifications.tasks import deliver_business
                        from apps.obligations.services import reminders

                        flags, _ = BusinessSettings.objects.get_or_create()
                        if not flags.read_only:
                            reminders()
                            # A scan whose worker was killed (out of memory, a reboot, a stop past its grace) kept its
                            # file's lock for good: freed here, each death counted against the file.
                            from core.queue import release_stalled_scans
                            from apps.documents.services import SCAN_STOPPED, scan_interrupted

                            for did in release_stalled_scans(bid):
                                scan_interrupted(did)
                            if housekeeping:
                                # A line left «Στάλθηκε» with only files the virus check refused is the
                                # client's again: those whose check ended before that rule (the upgrade).
                                from apps.obligations.document_requests import return_unanswered

                                return_unanswered()
                            # One waiting scan per file, and a failed one waits five minutes before the next try, so a
                            # slow scanner or store does not fill the queue.
                            from datetime import timedelta

                            settled = timezone.now() - timedelta(minutes=5)
                            for did in (
                                Document.objects.filter(scan_state="quarantined", updated_at__lt=settled)
                                .exclude(scan_detail=SCAN_STOPPED)
                                .values_list("id", flat=True)[:100]
                            ):
                                defer_reliably(
                                    scan_document,
                                    lock=f"scan:{did}",
                                    business_id=str(bid),
                                    document_id=str(did),
                                )
                            # A lease lost during external sending has an ambiguous outcome; never blindly send twice.
                            from apps.notifications.services import mark_ambiguous_sends, waiting_to_send

                            mark_ambiguous_sends(timezone.now())
                            if waiting_to_send(timezone.now()):
                                defer_reliably(deliver_business, lock=f"deliver:{bid}", business_id=str(bid))
                        else:
                            # Paused: nothing new starts, but an approval nobody may decide any more still lets go of
                            # its file.
                            from apps.approvals.services import cancel_unreachable, retire_stale

                            cancel_unreachable("no_access")
                            retire_stale()  # nor one about a report version another has replaced
                        # Stuck work becomes an office alert (also while read-only: someone must look at it).
                        from apps.businesses.services import scan_for_alerts

                        raised = scan_for_alerts(timezone.now())
                        # Documents asked for past their date reach the office, and the client's words with «Δεν
                        # υπάρχει» leave after their 30 days, also while read-only (obligations/document_requests.py).
                        from apps.obligations.document_requests import lapse

                        lapse(timezone.now())
                        if retention:
                            # Finished work keeps no copies. The office's files in the client's folders go after 30
                            # days, with the switch or without; with RELAY_PURGE on, everything else goes after its 30
                            # days once the office archive holds it.
                            # One batch of each list here; the rest below, each batch in a transaction of its
                            # own, so the client's writes are not kept waiting by a backlog (relay.services.Turn).
                            from apps.ai_jobs.services import close_unserved
                            from apps.documents.services import expire_folder
                            from apps.publishing.services import release_unchecked
                            from apps.relay.services import Turn, clean_finished_work, sweep as relay_sweep

                            close_unserved()  # what a piece switched off had queued keeps no copy
                            release_unchecked()  # and the reports that waited for it go to a person
                            clean_finished_work()
                            turn = Turn()
                            expire_folder(turn=turn)
                            relay_sweep(turn=turn)
                        # The office's numbers for this client (core/digest.py): every change through its pages counts
                        # them at once; here what time and background work changed, such as a deadline running late.
                        from core.digest import due as digest_due, refresh_after_change

                        if (raised or retention or digest_due()) and not refresh_after_change():
                            failed += 1  # stale counts on the office's pages withhold the heartbeat
                    while turn is not None and turn.more:
                        turn.more = False
                        with tenant_context(bid):
                            lock_audit_chain()
                            expire_folder(turn=turn)
                            relay_sweep(turn=turn)
                            if not turn.more and not refresh_after_change():
                                failed += 1  # as above: stale counts withhold the heartbeat
                    # Staged uploads whose transaction rolled back; outside the locked transaction (storage I/O).
                    if housekeeping:
                        from apps.documents.storage import reconcile_orphans

                        reconcile_orphans(bid)
                    # Stored objects of files purged over an hour ago; outside the locked transaction (storage I/O).
                    if retention:
                        from apps.relay.services import delete_objects

                        delete_objects(bid)
                    if first:
                        # Upgrade path: cache numbers figures for submissions scanned before they were cached.
                        from apps.publishing.services import backfill_figures

                        backfill_figures(bid)
                except Exception as exc:
                    failed += 1
                    self.stderr.write(
                        "Business sweep failed: " + type(exc).__name__
                    )  # No client payload in logs.
            try:  # a device made or locked, whose person's other clients a restart left unrecorded
                from apps.accounts.models import Device
                from apps.accounts.services import recorded_elsewhere

                for device in Device.objects.exclude(unrecorded="").order_by("created_at")[:50]:
                    failed += not recorded_elsewhere(device)  # a client not reached is a failure
            except Exception as exc:
                failed += 1
                self.stderr.write("Device lock records failed: " + type(exc).__name__)
            if housekeeping:
                try:  # sign-in state past its end: sessions and rate windows (a day's margin)
                    from datetime import timedelta
                    from django.contrib.sessions.models import Session
                    from apps.accounts.models import RateBucket

                    now = timezone.now()
                    Session.objects.filter(expire_date__lt=now).delete()
                    RateBucket.objects.filter(reset_at__lt=now - timedelta(days=1)).delete()
                except Exception as exc:
                    failed += 1
                    self.stderr.write("Housekeeping failed: " + type(exc).__name__)
            # A pass with a failure leaves the hourly and ten-minute work due: it is done again on the next pass until
            # one finishes, so a pass between two of its turns never pings over it.
            if housekeeping and not failed:
                last_housekeeping = time.monotonic()
            if retention and not failed:
                last_retention = time.monotonic()
            if not failed and not opt["business"]:
                # For the status page (core/heartbeat.py), by the rule of the ping below: only a pass that finished for
                # every business says the sweep is well. Every such pass, so the page is never older than one.
                from core.heartbeat import beat

                beat("sweep")
            if failed:
                self.stderr.write(f"Sweep pass finished with {failed} failure(s); no heartbeat")
            elif not opt["business"] and (
                last_beat is None or time.monotonic() - last_beat >= HEARTBEAT_SECONDS
            ):
                # Only a pass over every business says the sweep is well; a run for a few is someone's manual check.
                if heartbeat(os.getenv("SWEEP_HEARTBEAT_URL", "")):
                    last_beat = time.monotonic()
            if not opt["loop"]:
                break
            time.sleep(60)
