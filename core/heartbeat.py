"""Whether the server's background parts are alive, for the public status page (`/health/status/`, core/views.py) and
the operations report: a check from outside can then tell when One quietly stopped working.

One row per part in `businesses_heartbeat` (name, time, ok), written with the database's own clock and read against
it, so the containers' clocks never matter:

- `sweep`: after each pass that finished for every business (the rule of its outside ping, sweep.py);
- `ops_report`: at the end of each run, with whether it raised an alert about the server (a notice waiting for a
  person's decision is the office's work and is left out: `OFFICE_DECISIONS` in ops_report.py);
- `backup`: by `manage.py heartbeat backup`, which the backup's timer runs after a backup that succeeded. The backup's
  own database role only reads (deploy/backup-role.sql) and stays so; the worker role writes this row;
- `offsite`: by `manage.py heartbeat offsite`, after the copy of the backup outside the server was pushed and
  compared. Optional: a server without that copy never reports it and is not held to it.

The web role reads the table and cannot write it (deploy/grants.sql). Why the server is not well is said on the server
only (the web log, `ops_report`): the page answers one word."""

import logging
import time
from django.db import connection, transaction

# Minutes of silence after which a part counts as stopped: the one place for these.
#   sweep: a pass, a minute's wait, the next pass (sweep --loop); 15 minutes is the deadline MONITORING.md already set.
#   ops_report: its timer runs it every 5 minutes; 20 is three missed runs and some room.
#   backup: its timer runs daily (02:30, 03:30 on the test copy, up to 10 minutes later); 30 hours is one missed night.
#   offsite: the copy of the backup outside the server, daily after the backup.
STALE_MINUTES = {"sweep": 15, "ops_report": 20, "backup": 30 * 60, "offsite": 30 * 60}
# A part only some servers have: it counts from the day it first reports, and from then on its silence shows.
OPTIONAL = ("offsite",)
STATUS_CACHE_SECONDS = 30

WRITE = (
    "INSERT INTO businesses_heartbeat (name, at, ok) VALUES (%s, now(), %s) "
    "ON CONFLICT (name) DO UPDATE SET at = EXCLUDED.at, ok = EXCLUDED.ok"
)
READ = "SELECT name, ok, floor(extract(epoch FROM now() - at) / 60)::int FROM businesses_heartbeat"


def beat(name, ok=True):
    """Record that `name` finished now. True when written. A write that fails is logged and never raised: a part that
    cannot say it is alive goes on with its work, and its silence shows on the status page."""
    if name not in STALE_MINUTES:
        raise ValueError("unknown heartbeat")
    try:
        with (
            transaction.atomic(),
            connection.cursor() as cursor,
        ):  # its own savepoint inside a caller's transaction
            cursor.execute(WRITE, [name, bool(ok)])
        return True
    except Exception as exc:
        logging.getLogger("techmerion.health").warning(
            "Heartbeat %s not recorded: %s", name, type(exc).__name__
        )
        return False


def read():
    """{name: (ok, minutes since)} for every part that ever reported. One small read, no tenant, no lock."""
    with connection.cursor() as cursor:
        cursor.execute(READ)
        return {name: (ok, minutes) for name, ok, minutes in cursor.fetchall()}


def problems(beats, names=tuple(STALE_MINUTES)):
    """What is wrong among `names`, as fixed words (never data): a part that never reported, one silent past its
    minutes, or one whose last run said it was not well."""
    found = []
    for name in names:
        if name not in beats:
            if name not in OPTIONAL:
                found.append(f"{name}_heartbeat_missing")
            continue
        ok, minutes = beats[name]
        if minutes > STALE_MINUTES[name]:
            found.append(f"{name}_heartbeat_minutes>{STALE_MINUTES[name]}")
        elif not ok:
            found.append(f"{name}_alert")
    return found


_status = None  # (when read, well): kept per web process for STATUS_CACHE_SECONDS


def status_ok():
    """Whether everything is well, for the anonymous status page: read at most once every STATUS_CACHE_SECONDS in each
    web process, whoever asks and however often. Anything that goes wrong (the database not answering first of all)
    reads as not well, and that answer is kept as long as a good one, so a page nobody signs in for cannot be used
    to make the server try its database again and again."""
    global _status
    if _status and time.monotonic() - _status[0] < STATUS_CACHE_SECONDS:
        return _status[1]
    try:
        found = problems(read())
    except Exception as exc:
        found = ["database_" + type(exc).__name__]
    if found:
        logging.getLogger("techmerion.health").warning("Status degraded: %s", ", ".join(found))
    _status = (time.monotonic(), not found)
    return not found
