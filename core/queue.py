"""Job dispatch is an optimization, not the durable source of pending work.
Domain rows (quarantined documents, submissions, notifications) survive a defer failure.
The sweep management command re-enqueues those rows; jobs are idempotent.
"""

import logging
from django.db import transaction


def defer_reliably(task, lock=None, **kwargs):
    """`lock` keeps at most one waiting and one running job per key: the
    sweep re-offers stuck work every few minutes, and during an outage that must not pile up copies."""

    def schedule():
        from procrastinate.exceptions import AlreadyEnqueued

        try:
            (task.configure(lock=lock, queueing_lock=lock) if lock else task).defer(**kwargs)
        except AlreadyEnqueued:
            pass  # the same work is already waiting
        except Exception:
            logging.getLogger("techmerion.jobs").warning(
                "Job dispatch unavailable; durable work remains pending"
            )

    transaction.on_commit(schedule)


STALLED = (
    "UPDATE procrastinate_jobs SET status = 'failed', attempts = attempts + 1, abort_requested = false "
    "WHERE status = 'doing' AND queue_name = %s AND id IN (SELECT job.id FROM procrastinate_jobs job "
    "LEFT JOIN procrastinate_workers worker ON worker.id = job.worker_id WHERE job.status = 'doing' "
    "AND (worker.id IS NULL OR worker.last_heartbeat < now() - make_interval(secs => %s)))"
)


def release_stalled_jobs(queue="delivery", seconds_since_heartbeat=60):
    """A worker killed mid-job (stopped past its grace period, or out of memory) leaves the job 'doing' for ever, and
    its lock with it: no later job with that lock starts, so a business's notices stayed queued. Jobs of
    workers whose heartbeat stopped (a live one beats every 10 seconds, sends included) are marked failed; the
    notification rows still say what is pending, an interrupted send turns 'unknown' when its lease runs out and is
    never sent twice, and the sweep offers the work again. Not for files: a file that killed the files worker would be
    scanned again, and kill it again, so those go through release_stalled_scans, which counts each death."""
    from django.db import connection

    with connection.cursor() as cursor:
        cursor.execute(STALLED + " RETURNING id", [queue, seconds_since_heartbeat])
        return [row[0] for row in cursor.fetchall()]


def release_stalled_scans(business_id, seconds_since_heartbeat=60):
    """The same for one business's scans, inside its tenant context and in the transaction that counts them (the
    sweep): a scan killed with its worker kept its file quarantined for good. Returns the ids of the files
    whose worker died, for documents.services.scan_interrupted to count: after SCAN_DEATHS a file is not scanned again,
    so a file that kills the worker cannot do it for ever."""
    from django.db import connection

    with connection.cursor() as cursor:
        cursor.execute(
            STALLED + " AND args->>'business_id' = %s RETURNING args->>'document_id'",
            ["files", seconds_since_heartbeat, str(business_id)],
        )
        return [row[0] for row in cursor.fetchall()]
