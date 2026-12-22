"""OPS-01..03 and OPS-07..09: a remote database is used only with its identity verified, backups and restores included;
images hold only what the app runs; dependencies install only as locked and hashed; a rollback serves the old
release's own scripts; the operations report gives counts and ages, never who or what; the public status page says one
word; and the security log holds a line for each refused sign-in or key, with ids and the client's address only."""

import io
import json
import logging
import os
import re
import secrets
import subprocess
import sys
import uuid
from contextlib import contextmanager
from pathlib import Path
import pytest
from django.conf import settings as django_settings
from django.core.management import call_command
from core.tenancy import tenant_context
from core.validation import db_transport_error
from apps.notifications.models import Notification
from apps.notifications.services import notify

ROOT = Path(django_settings.BASE_DIR)
CA = str(ROOT / "manage.py")  # any readable file stands in for the provider's CA file


# OPS-01: database transport ----------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "host,mode,ca,refused",
    [
        ("/var/run/postgresql", "", "", ""),
        ("127.0.0.1", "", "", ""),
        ("localhost", "disable", "", ""),
        ("::1", "", "", ""),
        ("db.example.test", "", "", "verify-full"),
        ("db.example.test", "prefer", CA, "verify-full"),
        ("db.example.test", "require", CA, "verify-full"),
        ("db.example.test", "verify-ca", CA, "verify-full"),
        ("db.example.test", "verify-full", "", "CA file"),
        ("db.example.test", "verify-full", "/no/such/ca.pem", "not readable"),
        ("10.0.0.5", "require", CA, "verify-full"),
        ("db.example.test", "verify-full", CA, ""),
    ],
)
def test_a_remote_database_is_used_only_with_its_identity_verified(host, mode, ca, refused):
    reason = db_transport_error(host, mode, ca)
    assert (refused in reason) if refused else reason == ""


def test_production_does_not_start_on_an_unverified_remote_database():
    env = {
        **os.environ,
        "TECHMERION_MODE": "production",
        "PGHOST": "db.example.test",
        "PGSSLMODE": "require",
        "PUBLIC_ORIGIN": "https://portal.example.test",
        "DJANGO_SETTINGS_MODULE": "config.settings",
        "DJANGO_SECRET_KEY": "synthetic-" + secrets.token_hex(24),
    }
    run = subprocess.run(
        [sys.executable, "-c", "import django; django.setup()"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert run.returncode != 0 and "Production database transport" in run.stderr


def test_production_names_the_settings_it_still_needs_and_never_their_values():
    env = {
        **os.environ,
        "TECHMERION_MODE": "production",
        "PGHOST": "/var/run/postgresql",
        "PUBLIC_ORIGIN": "https://portal.example.test",
        "DJANGO_SETTINGS_MODULE": "config.settings",
        "DJANGO_SECRET_KEY": "synthetic-" + secrets.token_hex(24),
        "EMAIL_HOST": "relay.synthetic.test",
        "DEFAULT_FROM_EMAIL": "Techmerion <no-reply@example.test>",
    }
    env.pop("CLAMAV_HOST", None)  # CI sets it for its scanner service; here it is a setting still needed
    run = subprocess.run(
        [sys.executable, "-c", "import django; django.setup()"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    named = [line for line in run.stderr.splitlines() if "configuration incomplete:" in line]
    assert run.returncode != 0 and named, run.stderr[-400:]
    assert "DEFAULT_FROM_EMAIL" in named[-1] and "CLAMAV_HOST" in named[-1] and "EMAIL_HOST," not in named[-1]
    assert "example.test" not in named[-1] and "synthetic" not in named[-1]


@pytest.mark.parametrize("tool", ["backup", "restore"])
def test_backup_and_restore_refuse_an_unverified_remote_database_before_connecting(
    tool, tmp_path, monkeypatch
):
    import psycopg

    connected = []
    monkeypatch.setattr(
        psycopg, "connect", lambda *args, **kwargs: connected.append(args) or pytest.fail("connected")
    )
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: pytest.fail("ran " + str(args[0][:1])))
    monkeypatch.setenv("PGHOST", "db.example.test")
    monkeypatch.setenv("PGSSLMODE", "require")
    monkeypatch.setenv("PGUSER", "techmerion_backup")
    sys.path.insert(0, str(ROOT / "tools"))
    try:
        with pytest.raises(ValueError, match="verify-full"):
            if tool == "backup":
                from backup import backup

                backup(tmp_path / "run-synthetic")
            else:
                from restore_check import restore

                restore(tmp_path, "restore_check_synthetic", tmp_path / "objects")
    finally:
        sys.path.remove(str(ROOT / "tools"))
    assert (
        connected == [] and not (tmp_path / "run-synthetic").exists() and not (tmp_path / "objects").exists()
    )


# OPS-02 and OPS-03: what goes into an image ------------------------------------------------------------------------

DOCKERFILES = sorted((ROOT / "deploy").glob("*Dockerfile"))


@pytest.mark.parametrize("dockerfile", DOCKERFILES, ids=lambda path: path.name)
def test_an_image_copies_only_an_allowlist(dockerfile):
    for line in dockerfile.read_text(encoding="utf-8").splitlines():
        words = line.split()
        if words and words[0] in {"COPY", "ADD"}:
            sources = [word for word in words[1:-1] if not word.startswith("--")]
            assert not {".", "./", "*", "/"} & set(sources), line
            assert not any(".env" in source or source.endswith((".key", ".pem")) for source in sources), line


def test_the_build_context_leaves_out_local_secrets():
    ignored = set((ROOT / ".dockerignore").read_text(encoding="utf-8").split())
    assert {".env", ".env.*", "*.key", "*.pem", ".runtime/", ".git/"} <= ignored


def test_the_app_installs_only_locked_and_hashed_dependencies():
    lock = (ROOT / "requirements.lock").read_text(encoding="utf-8").replace("\\\n", " ")
    entries = [line for line in lock.splitlines() if line.strip() and not line.lstrip().startswith("#")]
    for entry in entries:  # name==version [; marker] and a sha256 hash for each file
        assert re.match(r"^[A-Za-z0-9_.\-\[\]]+==\S+", entry) and re.search(
            r"--hash=sha256:[0-9a-f]{64}", entry
        ), entry
    pinned = {re.sub(r"[-_.]+", "-", entry.split("==")[0].split("[")[0]).lower() for entry in entries}
    declared = {
        re.sub(r"[-_.]+", "-", re.split(r"[<>=!~\[; ]", line.strip())[0]).lower()
        for line in (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith(("#", "-"))
    }
    assert declared <= pinned, declared - pinned
    app = (ROOT / "deploy" / "Dockerfile").read_text(encoding="utf-8")
    assert "--require-hashes" in app and "-r requirements.lock" in app


COMPOSE = [ROOT / "deploy" / "compose.production.yml"]


@pytest.mark.parametrize("compose", COMPOSE, ids=lambda path: path.parent.name + "/" + path.name)
def test_a_release_serves_its_own_static_files(compose):
    commands = [line for line in compose.read_text(encoding="utf-8").splitlines() if "collectstatic" in line]
    assert commands
    for line in commands:
        assert "--clear" in line, line


# OPS-07: the operations report ---------------------------------------------------------------------------------


def test_the_operations_report_gives_counts_and_ages_never_who_or_what(cast, monkeypatch):
    import core.directory

    monkeypatch.setattr(core.directory, "active_business_ids", lambda: [cast.A.id])
    with tenant_context(cast.A.id):
        notify(cast.owner_a, "synthetic:1", "Διαβάστε.", f"/b/{cast.A.id}/", channels=["email"])
        item = Notification.objects.get(event_key="synthetic:1")
        Notification.objects.filter(id=item.id).update(status="unknown")
    out = io.StringIO()
    with pytest.raises(SystemExit) as stopped:
        call_command("ops_report", stdout=out)
    report = json.loads(out.getvalue())
    assert stopped.value.code == 2 and report["totals"]["unknown_deliveries"] == 1
    text = out.getvalue()
    for secret in (str(cast.A.id), cast.A.afm, cast.A.name, cast.owner_a.email, str(item.id), "Διαβάστε"):
        assert secret not in text, secret


def test_a_publication_waiting_for_review_is_the_offices_work_not_an_alarm():
    """A report with images waiting for a person's review made every five-minute report fail."""
    from apps.businesses.management.commands.ops_report import evaluate

    healthy = {
        "totals": {
            "queued_notification_minutes": 0,
            "quarantined_upload_minutes": 0,
            "queued_ai_job_minutes": 0,
            "expired_ai_lease_minutes": 0,
            "blocked_sends": {},
            "unknown_deliveries": 0,
            "undelivered": 0,
            "alerts": {"publication_review": 1},
        },
        "queue_head_minutes": 0,
        "failed_businesses": 0,
    }
    assert evaluate(healthy) == []
    healthy["totals"]["alerts"]["publication_stalled"] = 1
    assert evaluate(healthy) == ["open_publication_stalled=1"]


def test_the_operations_report_names_a_send_refused_for_good_by_its_class(cast, monkeypatch):
    import core.directory
    from apps.notifications.models import NotificationAttempt
    from django.utils import timezone

    monkeypatch.setattr(core.directory, "active_business_ids", lambda: [cast.A.id])
    with tenant_context(cast.A.id):
        for key, code in (
            ("synthetic:1", "smtp_refused"),
            ("synthetic:2", "destination_expired"),
            ("synthetic:3", "expired_before_send"),
        ):  # Cancelled in time, not refused
            notify(cast.owner_a, key, "Διαβάστε.", f"/b/{cast.A.id}/", channels=["email"])
            item = Notification.objects.get(event_key=key)
            Notification.objects.filter(id=item.id).update(status="blocked")
            NotificationAttempt.objects.create(
                notification=item, number=1, status="blocked", error_code=code, finished_at=timezone.now()
            )
    out = io.StringIO()
    with pytest.raises(SystemExit) as stopped:
        call_command("ops_report", stdout=out)
    report = json.loads(out.getvalue())
    assert stopped.value.code == 2 and report["totals"]["blocked_sends"] == {"smtp_refused": 1}
    assert "blocked_sends_smtp_refused=1" in report["alerts"]


def test_a_notice_held_for_quiet_hours_is_late_only_from_when_it_could_go(cast, monkeypatch):
    """A notice's wait was counted from when it was made, so every notice held overnight for quiet hours
    raised the alarm at nine in the morning. It is counted from when it could go."""
    import core.directory
    from datetime import timedelta
    from django.utils import timezone

    monkeypatch.setattr(core.directory, "active_business_ids", lambda: [cast.A.id])

    def waited(key, made, free):
        now = timezone.now()
        with tenant_context(cast.A.id):
            notify(cast.owner_a, key, "Διαβάστε.", f"/b/{cast.A.id}/", channels=["email"])
            Notification.objects.filter(event_key=key).update(created_at=now - made, available_at=now - free)

    def report():
        out = io.StringIO()
        try:
            call_command("ops_report", stdout=out)
        except SystemExit:  # an alert elsewhere (the job queue's head, unreadable here) exits 2
            pass
        return json.loads(out.getvalue())

    waited("synthetic:overnight", timedelta(hours=11), timedelta(minutes=5))
    first = report()
    assert first["totals"]["queued_notification_minutes"] == 5
    assert not any(alert.startswith("queued_notification_minutes") for alert in first["alerts"])
    waited("synthetic:stuck", timedelta(minutes=50), timedelta(minutes=45))
    second = report()
    assert second["totals"]["queued_notification_minutes"] == 45
    assert "queued_notification_minutes>30" in second["alerts"]


# A mistake in the code is neither the request's fault nor silent --------------------------------------------


@contextmanager
def logged(name, level=logging.WARNING):
    """The records one logger makes while the block runs (CI runs pytest with -p no:logging: there is no caplog)."""
    records, handler, logger = [], logging.Handler(level), logging.getLogger(name)
    handler.emit = records.append
    before = logger.level
    logger.addHandler(handler)
    if logger.getEffectiveLevel() > level:
        logger.setLevel(level)
    try:
        yield records
    finally:
        logger.removeHandler(handler)
        logger.setLevel(before)


def test_an_error_no_check_named_is_still_400_and_is_logged_without_what_was_sent(cast, monkeypatch):
    """Any ValueError, TypeError or KeyError out of a view was answered 400 and nothing was logged."""
    from apps.obligations import services
    from tests.support.acts import post

    sent = "SYNTHETIC-" + "SENT-VALUE"  # what an error's message may quote: never in a line the log shows

    def broken(*args, **kwargs):
        raise ValueError(sent)

    monkeypatch.setattr(services, "create_obligation", broken)
    with logged("techmerion.requests") as records:
        response = post(cast, "admin", "office/obligations/create/", {"title": "SYNTHETIC"})
    # In words for the person, never the code alone (core/http.py NOT_DONE).
    assert (response.status_code, response.json()) == (
        400,
        {"error": "invalid_request", "message": "Η ενέργεια δεν ολοκληρώθηκε."},
    )
    lines = [logging.Formatter().format(record) for record in records]
    assert len(lines) == 1 and "ValueError" in lines[0] and "in broken" in lines[0], lines
    assert sent not in lines[0]


def test_a_mistake_in_sign_in_or_activation_is_logged_and_a_refusal_is_not(db):
    """The sign-in and activation routes answered any unexpected error as a refused sign-in, unlogged. A
    refusal, a wrong PIN say, is an answer and not a mistake: the security log has its line (core/security_log.py)."""
    from types import SimpleNamespace
    from django.test import RequestFactory
    from apps.accounts.views import auth_result
    from core.errors import DomainError

    sent = "SYNTHETIC-" + "SENT-VALUE"
    request = RequestFactory().post("/auth/synthetic/", data="{}", content_type="application/json")
    request.session = SimpleNamespace(session_key="synthetic")

    def failing(error):
        def handler(_data):
            raise error

        return handler

    with logged("techmerion.requests") as records:
        assert auth_result(request, failing(RuntimeError(sent))).status_code == 400
        assert auth_result(request, failing(KeyError(sent))).status_code == 400
        assert auth_result(request, failing(DomainError("wrong_pin", sent, 401))).status_code == 401
    lines = [logging.Formatter().format(record) for record in records]
    assert len(lines) == 2 and "RuntimeError" in lines[0] and "KeyError" in lines[1], lines
    assert not any(sent in line for line in lines)


def test_a_page_that_fails_while_it_renders_is_a_server_error(cast, settings, tmp_path):
    """A stale static build answered every page 400, with nothing logged: the missing manifest entry of a static file,
    raised while the page rendered. It is a server error, logged whole."""
    settings.STATIC_ROOT = str(tmp_path)  # a build without the manifest
    settings.STORAGES = {
        **settings.STORAGES,
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.ManifestStaticFilesStorage"},
    }
    client = cast.client("owner_a")
    client.raise_request_exception = False
    with logged("django.request", logging.ERROR) as records:
        response = client.get(cast.page(cast.A))
    assert response.status_code == 500
    assert any(record.exc_info and "manifest" in str(record.exc_info[1]) for record in records), records


def test_the_operations_report_counts_an_ai_job_whose_lease_ran_out(cast, monkeypatch):
    """A job the only worker took and never finished left every count while that worker stayed down."""
    import uuid
    import core.directory
    from datetime import timedelta
    from django.utils import timezone
    from apps.ai_jobs.models import AIJob

    monkeypatch.setattr(core.directory, "active_business_ids", lambda: [cast.A.id])
    with tenant_context(cast.A.id):
        AIJob.objects.create(
            kind="draft_reply",
            subject_kind="message",
            subject_id=uuid.uuid4(),
            status="leased",
            lease_until=timezone.now() - timedelta(minutes=45),
        )
    out = io.StringIO()
    with pytest.raises(SystemExit) as stopped:
        call_command("ops_report", stdout=out)
    report = json.loads(out.getvalue())
    assert stopped.value.code == 2 and report["totals"]["expired_ai_lease_minutes"] >= 45


def test_the_operations_report_counts_device_work_the_sweep_has_not_finished(cast, monkeypatch):
    """A lock's records that kept failing showed nowhere but the missing heartbeat."""
    import core.directory
    from datetime import timedelta
    from django.utils import timezone
    from apps.accounts.models import Device

    monkeypatch.setattr(core.directory, "active_business_ids", lambda: [cast.A.id])
    Device.objects.filter(id=cast.devices["admin"].id).update(
        unrecorded="device_locked", revoked_at=timezone.now() - timedelta(minutes=50)
    )
    out = io.StringIO()
    with pytest.raises(SystemExit) as stopped:
        call_command("ops_report", stdout=out)
    report = json.loads(out.getvalue())
    assert stopped.value.code == 2 and report["unfinished_device_minutes"] >= 50
    assert "unfinished_device_minutes>30" in report["alerts"]


def test_the_sweep_pings_its_heartbeat_only_after_a_pass_every_business_finished(cast, monkeypatch):
    """A stopped sweep, or one failing on a business every pass, showed nowhere while the queues were
    empty. The external monitor now hears from a finished pass only."""
    import apps.obligations.services
    import core.directory
    from apps.businesses.management.commands import sweep

    pinged = []
    monkeypatch.setenv("SWEEP_HEARTBEAT_URL", "https://heartbeat.invalid/sweep")
    monkeypatch.setattr(sweep, "heartbeat", lambda url: pinged.append(url) or True)
    monkeypatch.setattr(core.directory, "active_business_ids", lambda: [cast.A.id])
    call_command("sweep", business=[str(cast.A.id)], stdout=io.StringIO(), stderr=io.StringIO())
    assert pinged == []  # a run for a few businesses is a manual check, not the sweep's health
    call_command("sweep", stdout=io.StringIO(), stderr=io.StringIO())
    assert pinged == ["https://heartbeat.invalid/sweep"]

    def broken():
        raise RuntimeError("this business fails every pass")

    monkeypatch.setattr(apps.obligations.services, "reminders", broken)
    errors = io.StringIO()
    call_command("sweep", stdout=io.StringIO(), stderr=errors)
    assert len(pinged) == 1 and "no heartbeat" in errors.getvalue()


def test_a_failed_count_of_the_offices_numbers_withholds_the_heartbeat(cast, monkeypatch):
    """The count failed quietly, the office's pages kept stale numbers and the heartbeat went on."""
    import core.digest
    import core.directory
    from apps.businesses.management.commands import sweep

    pinged = []
    monkeypatch.setenv("SWEEP_HEARTBEAT_URL", "https://heartbeat.invalid/sweep")
    monkeypatch.setattr(sweep, "heartbeat", lambda url: pinged.append(url) or True)
    monkeypatch.setattr(core.directory, "active_business_ids", lambda: [cast.A.id])
    monkeypatch.setattr(core.digest, "due", lambda: True)

    def broken(*args):
        raise RuntimeError("SYNTHETIC")

    monkeypatch.setattr(core.digest, "refresh", broken)
    call_command("sweep", stdout=io.StringIO(), stderr=io.StringIO())
    assert pinged == []


def test_the_release_gate_names_a_case_whose_parameter_holds_double_colons_as_junit_does():
    """`[::1]` was split as a path, so the gate read two passed cases as not run."""
    from tools.release_check import junit_id

    assert junit_id("tests/rules/test_ops.py::test_x[::1-5432]") == "tests.rules.test_ops::test_x[::1-5432]"
    assert junit_id("tests/e2e/test_j01.py::Test::test_y[a]") == "tests.e2e.test_j01.Test::test_y[a]"


def test_every_failure_withholds_the_heartbeat_and_failed_periodic_work_is_done_again_next_pass(
    cast, monkeypatch
):
    """A failed release of stalled jobs, housekeeping, or a lock a client refused to record did not
    count; and a failed ten-minute pass was not tried again until the next ten minutes, the passes between pinging."""
    import core.directory
    import core.queue
    import time as real_time
    from apps.accounts import services as accounts
    from apps.businesses.management.commands import sweep
    import apps.relay.services as relay

    pinged = []
    monkeypatch.setenv("SWEEP_HEARTBEAT_URL", "https://heartbeat.invalid/sweep")
    monkeypatch.setattr(sweep, "heartbeat", lambda url: pinged.append(url) or True)
    monkeypatch.setattr(core.directory, "active_business_ids", lambda: [cast.A.id])

    class Stop(Exception):
        pass

    def passes(count):
        done = []

        def sleep(_seconds):
            done.append(1)
            if len(done) >= count:
                raise Stop

        monkeypatch.setattr(
            sweep,
            "time",
            type("Clock", (), {"monotonic": staticmethod(real_time.monotonic), "sleep": staticmethod(sleep)}),
        )
        with pytest.raises(Stop):
            call_command("sweep", loop=True, stdout=io.StringIO(), stderr=io.StringIO())

    def broken(*args, **kw):
        raise RuntimeError("SYNTHETIC")

    monkeypatch.setattr(core.queue, "release_stalled_jobs", broken)
    passes(1)
    assert pinged == []
    monkeypatch.undo()
    monkeypatch.setenv("SWEEP_HEARTBEAT_URL", "https://heartbeat.invalid/sweep")
    monkeypatch.setattr(sweep, "heartbeat", lambda url: pinged.append(url) or True)
    monkeypatch.setattr(core.directory, "active_business_ids", lambda: [cast.A.id])
    deletes = []
    real_delete = relay.delete_objects

    def failing_once(business_id):
        deletes.append(business_id)
        if len(deletes) == 1:
            raise RuntimeError("SYNTHETIC storage")
        return real_delete(business_id)

    monkeypatch.setattr(relay, "delete_objects", failing_once)
    passes(2)
    assert len(deletes) == 2 and pinged == [
        "https://heartbeat.invalid/sweep"
    ]  # tried again at once, then well
    monkeypatch.setattr(accounts, "recorded_elsewhere", lambda device, **kw: False)
    from django.utils import timezone
    from apps.accounts.models import Device

    Device.objects.filter(id=cast.devices["rep"].id).update(
        unrecorded="device_locked", revoked_at=timezone.now()
    )
    pinged.clear()
    passes(1)
    assert pinged == []


# OPS-08: the status page for a check from outside ----------------------------------------------------------------


@pytest.fixture
def beats(monkeypatch):
    """The heartbeats the status page reads, as a test sets them: {name: (ok, minutes since)}. Read again at every
    request (nothing kept between two)."""
    from core import heartbeat

    values = {"sweep": (True, 1), "ops_report": (True, 2), "backup": (True, 600)}
    monkeypatch.setattr(heartbeat, "read", lambda: dict(values))
    monkeypatch.setattr(heartbeat, "STATUS_CACHE_SECONDS", 0)
    monkeypatch.setattr(heartbeat, "_status", None)
    return values


def status_page():
    from django.test import Client

    return Client(enforce_csrf_checks=True).get("/health/status/")


def test_the_status_page_says_ok_only_while_every_part_reported_lately(beats):
    """No database fixture: with the heartbeats read elsewhere, the page touches the database nowhere else."""
    well = status_page()
    assert (well.status_code, well.json(), well["Cache-Control"]) == (200, {"status": "ok"}, "no-store")
    beats.update(
        sweep=(True, 15), ops_report=(True, 20), backup=(True, 30 * 60)
    )  # at their limits, still well
    assert status_page().status_code == 200
    for name, value in (
        ("sweep", (True, 16)),
        ("ops_report", (True, 21)),
        ("backup", (True, 30 * 60 + 1)),
        ("ops_report", (False, 1)),
        ("sweep", None),
        ("ops_report", None),
        ("backup", None),
    ):
        before = beats.get(name)
        if value is None:
            del beats[name]
        else:
            beats[name] = value
        degraded = status_page()
        assert (degraded.status_code, degraded.json()) == (503, {"status": "degraded"}), (name, value)
        assert degraded["Cache-Control"] == "no-store"
        beats[name] = before
    assert status_page().status_code == 200


def test_the_copy_outside_the_server_counts_from_its_first_report(beats):
    """OPS-08: a server that never pushed its backup elsewhere is not held to it; one that did is, from then on."""
    from core.heartbeat import problems

    assert "offsite" not in beats and status_page().status_code == 200
    beats["offsite"] = (True, 30 * 60)
    assert status_page().status_code == 200
    beats["offsite"] = (True, 30 * 60 + 1)
    assert status_page().status_code == 503
    assert problems({"sweep": (True, 1)}, ("sweep", "offsite")) == []
    assert problems({"offsite": (True, 1801)}, ("offsite",)) == ["offsite_heartbeat_minutes>1800"]


def test_the_status_page_tells_the_internet_one_word_and_the_server_why(beats):
    beats.clear()
    beats.update(sweep=(True, 4321), ops_report=(False, 3))
    with logged("techmerion.health") as records:
        response = status_page()
    assert response.status_code == 503 and response.content == b'{"status": "degraded"}'
    line = " ".join(record.getMessage() for record in records)
    assert (
        "sweep_heartbeat_minutes>15" in line
        and "ops_report_alert" in line
        and "backup_heartbeat_missing" in line
    )
    sent = response.content.decode() + " ".join(f"{k}: {v}" for k, v in response.items())
    for word in ("sweep", "backup", "ops_report", "heartbeat", "4321", "minutes", "alert", "techmerion"):
        assert word not in sent, word


def test_the_status_page_fails_closed_when_the_database_does_not_answer(monkeypatch, beats):
    from django.db import OperationalError
    from core import heartbeat

    def down():
        raise OperationalError("SYNTHETIC: the database is not there")

    monkeypatch.setattr(heartbeat, "read", down)
    with logged("techmerion.health") as records:
        response = status_page()
    assert (response.status_code, response.json()) == (503, {"status": "degraded"})
    assert (
        "database_OperationalError" in records[0].getMessage() and "SYNTHETIC" not in records[0].getMessage()
    )


def test_the_status_page_reads_the_database_once_in_thirty_seconds_whoever_asks(monkeypatch):
    import time
    from core import heartbeat

    reads, clock = [], [1000.0]

    def read():
        reads.append(clock[0])
        if len(reads) == 2:
            raise RuntimeError("the second read fails")
        return {"sweep": (True, 1), "ops_report": (True, 2), "backup": (True, 600)}

    assert heartbeat.STATUS_CACHE_SECONDS == 30
    monkeypatch.setattr(heartbeat, "_status", None)
    monkeypatch.setattr(heartbeat, "read", read)
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    assert [status_page().status_code for _ in range(5)] == [200] * 5 and len(reads) == 1
    clock[0] += 29
    assert status_page().status_code == 200 and len(reads) == 1
    clock[0] += 2
    assert [status_page().status_code for _ in range(5)] == [503] * 5 and len(
        reads
    ) == 2  # a failure is kept as long
    clock[0] += 31
    assert status_page().status_code == 200 and len(reads) == 3


def test_the_status_page_is_public_and_only_read(beats):
    from django.test import Client

    client = Client(enforce_csrf_checks=True)
    head = client.head("/health/status/")
    assert head.status_code == 200 and head.content == b""
    for method in ("post", "put", "delete", "patch"):
        assert getattr(client, method)("/health/status/").status_code in {403, 405}, method
    assert Client().post("/health/status/").status_code == 405
    alive = client.get("/health/")  # the plain liveness answer stays as it was
    assert (alive.status_code, alive.json()) == (200, {"status": "ok", "service": "techmerion-one"})


def test_the_web_role_reads_the_heartbeats_and_cannot_write_them(db):
    """The table holds no client data and has no row policy; its rights are deploy/grants.sql's. The suite runs as the
    web role: its write is refused for the right, not for the statement, which the worker role runs as it is."""
    import psycopg
    from django.db import connection, transaction
    from core import heartbeat

    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT has_table_privilege(current_user, 'businesses_heartbeat', p), "
            "has_table_privilege('techmerion_worker', 'businesses_heartbeat', p) "
            "FROM unnest(ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE']) AS p"
        )
        assert cursor.fetchall() == [(True, True), (False, True), (False, True), (False, False)]
        cursor.execute("SELECT relrowsecurity FROM pg_class WHERE relname = 'businesses_heartbeat'")
        assert cursor.fetchone() == (False,)
    scoped = json.loads((ROOT / "docs/SCOPED_TABLES.json").read_text())
    assert "businesses_heartbeat" not in scoped
    with pytest.raises(Exception) as refused, transaction.atomic(), connection.cursor() as cursor:
        cursor.execute(heartbeat.WRITE, ["sweep", True])
    assert isinstance(refused.value.__cause__, psycopg.errors.InsufficientPrivilege)
    with logged("techmerion.health") as records:
        assert (
            heartbeat.beat("sweep") is False
        )  # said in the log, never raised; the caller's transaction goes on
    assert "sweep" in records[0].getMessage()
    assert isinstance(heartbeat.read(), dict)
    with pytest.raises(ValueError):
        heartbeat.beat("something-else")


def test_the_sweep_records_itself_only_after_a_pass_every_business_finished(cast, monkeypatch):
    import apps.obligations.services
    import core.directory
    from core import heartbeat

    recorded = []
    monkeypatch.setattr(heartbeat, "beat", lambda name, ok=True: recorded.append((name, ok)) or True)
    monkeypatch.setattr(core.directory, "active_business_ids", lambda: [cast.A.id])
    call_command("sweep", business=[str(cast.A.id)], stdout=io.StringIO(), stderr=io.StringIO())
    assert recorded == []  # a run for a few businesses is someone's manual check
    call_command("sweep", stdout=io.StringIO(), stderr=io.StringIO())
    assert recorded == [("sweep", True)]

    def broken():
        raise RuntimeError("this business fails every pass")

    monkeypatch.setattr(apps.obligations.services, "reminders", broken)
    call_command("sweep", stdout=io.StringIO(), stderr=io.StringIO())
    assert recorded == [
        ("sweep", True)
    ]  # a pass with a failure says nothing: its silence shows after 15 minutes


def test_the_operations_report_records_each_run_and_whether_it_alerted(cast, monkeypatch):
    import core.directory
    from apps.businesses.management.commands import ops_report
    from core import heartbeat

    recorded = []
    monkeypatch.setattr(heartbeat, "beat", lambda name, ok=True: recorded.append((name, ok)) or True)
    monkeypatch.setattr(core.directory, "active_business_ids", lambda: [cast.A.id])
    monkeypatch.setattr(ops_report, "queue_head_minutes", lambda now: 0)  # the job queue is not readable here
    monkeypatch.setattr(ops_report, "heartbeat_minutes", lambda: {"sweep": 2, "backup": 700})
    out = io.StringIO()
    call_command("ops_report", stdout=out)  # no alert: exit 0
    report = json.loads(out.getvalue())
    assert report["alerts"] == [] and report["heartbeat_minutes"] == {"sweep": 2, "backup": 700}
    assert recorded == [("ops_report", True)]
    monkeypatch.setattr(ops_report, "heartbeat_minutes", lambda: {"sweep": 16, "backup": None})
    out = io.StringIO()
    with pytest.raises(SystemExit) as stopped:
        call_command("ops_report", stdout=out)
    assert stopped.value.code == 2 and recorded[-1] == ("ops_report", False)
    assert json.loads(out.getvalue())["alerts"] == ["sweep_heartbeat_minutes>15", "backup_heartbeat_missing"]


def test_a_notice_waiting_for_a_persons_decision_alerts_the_monitor_and_not_the_status_page(
    cast, monkeypatch
):
    import core.directory
    from apps.businesses.management.commands import ops_report
    from core import heartbeat

    recorded = []
    monkeypatch.setattr(heartbeat, "beat", lambda name, ok=True: recorded.append((name, ok)) or True)
    monkeypatch.setattr(core.directory, "active_business_ids", lambda: [cast.A.id])
    for alerts, server_is_well in (
        (["open_delivery_unknown=1", "unknown_deliveries=1"], True),
        (
            ["open_delivery_undelivered=2", "blocked_sends_reserved_email_destination=2", "undelivered=2"],
            True,
        ),
        (["blocked_sends_smtp_refused=1", "undelivered=1"], False),  # the relay may be refusing the sender
        (["blocked_sends_smtp_recipient_refused=1", "undelivered=1"], True),  # it refused one address
        (["mail_relay_unreachable=2"], False),
        (["open_scan_unavailable=1"], False),
        (["queued_notification_minutes>30"], False),
        (["unknown_deliveries=1", "sweep_heartbeat_minutes>15"], False),
    ):
        monkeypatch.setattr(ops_report, "evaluate", lambda report, alerts=alerts: list(alerts))
        out = io.StringIO()
        with pytest.raises(SystemExit) as stopped:  # the monitor alerts on every one of them, as before
            call_command("ops_report", stdout=out)
        assert stopped.value.code == 2 and json.loads(out.getvalue())["alerts"] == alerts
        assert recorded[-1] == ("ops_report", server_is_well), alerts


def test_the_report_tells_a_relay_out_of_reach_from_one_address_the_relay_refuses(cast, monkeypatch):
    """What the real rows make of it, not a list of alerts handed in. A relay that cannot be reached is the server's
    matter and turns the status page: two failed connections within the hour and no email through since. One failed
    try is a blip. An address the relay refuses is the office's matter and leaves the page alone."""
    import core.directory
    from datetime import timedelta
    from apps.businesses.management.commands import ops_report
    from apps.notifications.models import NotificationAttempt
    from core import heartbeat
    from django.utils import timezone

    recorded = []
    monkeypatch.setattr(heartbeat, "beat", lambda name, ok=True: recorded.append((name, ok)) or True)
    monkeypatch.setattr(core.directory, "active_business_ids", lambda: [cast.A.id, cast.B.id])
    monkeypatch.setattr(ops_report, "queue_head_minutes", lambda now: 0)  # the job queue is not readable here
    monkeypatch.setattr(ops_report, "heartbeat_minutes", lambda: {"sweep": 2, "backup": 700})
    now = timezone.now()

    def attempt(business, person, key, number, status, code, minutes_ago):
        with tenant_context(business.id):
            notify(person, key, "Διαβάστε.", f"/b/{business.id}/", channels=["email"])
            item = Notification.objects.get(event_key=key, channel="email")
            NotificationAttempt.objects.create(
                notification=item,
                number=number,
                status=status,
                error_code=code,
                finished_at=now - timedelta(minutes=minutes_ago),
            )

    def run():
        out = io.StringIO()
        try:
            call_command("ops_report", stdout=out)
            code = 0
        except SystemExit as stopped:
            code = stopped.code
        return code, json.loads(out.getvalue())["alerts"], recorded[-1][1]

    attempt(cast.A, cast.owner_a, "synthetic:relay", 1, "failed", "smtp_connect_failed", 20)
    assert run() == (0, [], True)  # one failed try: a blip
    attempt(cast.B, cast.owner_b, "synthetic:relay", 1, "failed", "smtp_connect_failed", 15)
    assert run() == (2, ["mail_relay_unreachable=2"], False)  # two, at two clients: one relay serves them all
    attempt(cast.A, cast.owner_a, "synthetic:relay", 2, "failed", "smtp_connect_failed", 70)
    assert run() == (2, ["mail_relay_unreachable=2"], False)  # over an hour ago: not counted
    attempt(cast.B, cast.owner_b, "synthetic:relay", 2, "sent", "", 10)
    assert run() == (0, [], True)  # an email went through after them: the relay answers again
    attempt(cast.A, cast.owner_a, "synthetic:relay", 3, "failed", "smtp_connect_failed", 5)
    attempt(cast.A, cast.owner_a, "synthetic:relay", 4, "failed", "smtp_connect_failed", 2)
    assert run() == (2, ["mail_relay_unreachable=2"], False)  # and down again after it
    attempt(cast.B, cast.owner_b, "synthetic:relay", 3, "sent", "", 1)
    attempt(cast.B, cast.owner_b, "synthetic:address", 1, "blocked", "smtp_recipient_refused", 1)
    code, alerts, server_is_well = run()
    assert (code, alerts, server_is_well) == (2, ["blocked_sends_smtp_recipient_refused=1"], True)
    attempt(cast.B, cast.owner_b, "synthetic:sender", 1, "blocked", "smtp_refused", 1)
    code, alerts, server_is_well = run()
    assert code == 2 and "blocked_sends_smtp_refused=1" in alerts and server_is_well is False


def quiet_ops_report():
    return {
        "totals": {
            "queued_notification_minutes": 0,
            "quarantined_upload_minutes": 0,
            "queued_ai_job_minutes": 0,
            "expired_ai_lease_minutes": 0,
            "blocked_sends": {},
            "unknown_deliveries": 0,
            "undelivered": 0,
            "alerts": {},
        },
        "queue_head_minutes": 0,
        "failed_businesses": 0,
    }


def test_the_operations_report_raises_a_sweep_or_a_backup_that_went_silent(db):
    from apps.businesses.management.commands.ops_report import evaluate, heartbeat_minutes

    report = quiet_ops_report()
    for ages, alerts in (
        ({"sweep": 15, "backup": 1800}, []),
        ({"sweep": 16, "backup": 1801}, ["sweep_heartbeat_minutes>15", "backup_heartbeat_minutes>1800"]),
        ({"sweep": None, "backup": 5}, ["sweep_heartbeat_missing"]),
        (None, ["heartbeats_unknown"]),
    ):  # the table not readable: unknown, not healthy
        assert evaluate({**report, "heartbeat_minutes": ages}) == alerts, ages
    assert set(heartbeat_minutes()) == {"sweep", "backup", "offsite"}  # read as the report's role reads it


def test_a_backup_is_recorded_only_after_it_succeeded_and_by_the_worker_role(monkeypatch):
    from django.core.management.base import CommandError
    from core import heartbeat

    recorded = []
    monkeypatch.setattr(heartbeat, "beat", lambda name, ok=True: recorded.append(name) or True)
    call_command("heartbeat", "backup", stdout=io.StringIO())
    assert recorded == ["backup"]
    with pytest.raises(CommandError):  # the sweep and the report record their own
        call_command("heartbeat", "sweep", stdout=io.StringIO())
    monkeypatch.setattr(heartbeat, "beat", lambda name, ok=True: False)
    with pytest.raises(CommandError):  # not written: the timer's unit fails and alerts
        call_command("heartbeat", "backup", stdout=io.StringIO())


# OPS-09: the security log ----------------------------------------------------------------------------------------

PLANTED = "SYNTHETIC-" + "PLANTED-SECRET-7f3a"  # sent where a secret goes: never in a line


@contextmanager
def security_lines():
    """The lines the security log gets while the block runs, as text and parsed."""
    with logged("techmerion.security", logging.INFO) as records:
        lines = []
        yield lines
        lines.extend(record.getMessage() for record in records)


def parsed(lines):
    return [json.loads(line) for line in lines]


FIELDS = {"at", "event", "outcome", "route", "ip", "person", "device", "key"}


def clean(lines, *secrets_sent):
    """Every line is one JSON object of the known fields, with none of what was sent as a secret."""
    for line in lines:
        assert "\n" not in line and set(json.loads(line)) <= FIELDS, line
        for secret in (PLANTED, *secrets_sent):
            assert secret and secret not in line, (secret, line)
    return True


def _activated(cast):
    """A browser with a device it activated through a link, signed out, and what it holds."""
    from tests.support.ceremony import Browser, JSON, link_parts
    from tests.support.world import unique_email

    email = unique_email("invitee")
    made = cast.client("owner_a").post(
        cast.page(cast.A, "people/invite/"),
        {"email": email, "role": "helper", "rights": "documents,messages"},
        headers=JSON,
    )
    invitation_id, token = link_parts(made.json()["activation_url"])
    browser = Browser(ip="198.51.100.21")
    response, pin = browser.activate(invitation_id, token)
    assert response.status_code == 200, response.content
    browser.forget_session()
    return browser, pin, response.json()["device_id"], invitation_id, token, email


def test_a_refused_sign_in_leaves_one_line_with_ids_only(cast):
    from apps.accounts.models import Device
    from tests.support.ceremony import Browser

    browser, pin, device_id, _invitation, token, email = _activated(cast)
    device = Device.objects.get(id=device_id)
    key = browser.cookie("device_key")
    wrong = f"{(int(pin) + 1) % 10**6:06d}"
    with security_lines() as lines:
        stranger = Browser(ip="198.51.100.22")
        assert stranger.sign_in(pin).status_code == 401  # no device key at all
        stranger.client.cookies["device_key"] = f"{device_id}.{PLANTED}"
        assert stranger.sign_in(pin).status_code == 401  # a live device, a key that does not open it
        assert browser.sign_in(wrong).status_code == 401  # the device's key, a wrong PIN
        assert browser.sign_in("12345").status_code == 400  # not six digits: no try counted
        assert browser.sign_in(pin).status_code == 200  # a sign-in that works: no line
    known = {"device": device_id, "person": str(device.person_id)}
    assert [{k: v for k, v in line.items() if k != "at"} for line in parsed(lines)] == [
        {
            "event": "sign_in_refused",
            "outcome": "device_key_missing",
            "route": "login_pin",
            "ip": "198.51.100.22",
        },
        {
            "event": "sign_in_refused",
            "outcome": "device_key_refused",
            "route": "login_pin",
            "ip": "198.51.100.22",
            **known,
        },
        {
            "event": "sign_in_refused",
            "outcome": "wrong_pin",
            "route": "login_pin",
            "ip": "198.51.100.21",
            **known,
        },
        {
            "event": "sign_in_refused",
            "outcome": "pin_format",
            "route": "login_pin",
            "ip": "198.51.100.21",
        },
    ]
    assert clean(
        lines,
        key,
        key.split(".")[1],
        token,
        email,
        pin,
        wrong,
        browser.cookie("techmerion_session"),
    )


def test_the_sign_in_pages_question_leaves_a_line_only_for_a_key_that_opens_no_device(cast):
    """With DEVICE-12: a device whose key is refused is shown no PIN field, so it may never try a sign-in. The line the
    sign-in would have left is written when its page asks; a browser with no key at all is only a page view."""
    from apps.accounts.models import Device
    from tests.support.ceremony import Browser

    browser, pin, device_id, _invitation, token, email = _activated(cast)
    device = Device.objects.get(id=device_id)
    key = browser.cookie("device_key")
    no, yes = {"activated": False}, {"activated": True}
    with security_lines() as lines:
        assert Browser(ip="198.51.100.25").get("/auth/device/").json() == no  # no key: no line
        assert browser.get("/auth/device/").json() == yes  # a working key: no line
        stranger = Browser(ip="198.51.100.26")
        stranger.client.cookies["device_key"] = f"{device_id}.{PLANTED}"
        assert stranger.get("/auth/device/").json() == no  # a live device, a key not its own
        Device.objects.filter(id=device_id).update(revoked_at=timezone_now())
        assert browser.get("/auth/device/").json() == no  # its own key, the device locked
    refused = {"event": "sign_in_refused", "outcome": "device_key_refused", "route": "device_state"}
    assert [{k: v for k, v in line.items() if k != "at"} for line in parsed(lines)] == [
        {**refused, "ip": "198.51.100.26", "device": device_id, "person": str(device.person_id)},
        {**refused, "ip": "198.51.100.21"},
    ]
    assert clean(lines, key, key.split(".")[1], token, email, pin)


def test_a_refused_activation_leaves_one_line_and_never_its_link(cast):
    from apps.accounts.models import Device
    from apps.accounts.services import TERMS_VERSION
    from tests.support.ceremony import Browser

    _browser, _pin, device_id, invitation_id, token, email = _activated(cast)
    person = Device.objects.get(id=device_id).person_id
    with security_lines() as lines:
        other = Browser(ip="198.51.100.23")
        wrong = other.post(
            "/auth/activation/start/",
            {"invitation_id": invitation_id, "token": PLANTED, "terms_version": TERMS_VERSION},
        )
        assert (wrong.status_code, wrong.json()["error"]) == (400, "invalid_invitation")
        again = other.start(
            invitation_id, token
        )  # the genuine link, already used by a device that was opened
        assert (again.status_code, again.json()["error"]) == (409, "invitation_already_used")
        assert other.register(str(uuid.uuid4()), "135790").status_code == 400  # no such activation
        assert other.post("/auth/activation/pin/", {"pin": "135790"}).status_code == 400  # none named
    assert [
        (line["event"], line["outcome"], line["route"], line.get("person")) for line in parsed(lines)
    ] == [
        ("activation_refused", "invalid_invitation", "activation_start", None),
        ("activation_refused", "invitation_already_used", "activation_start", str(person)),
        ("activation_refused", "activation_not_verified", "activation_pin", None),
        ("activation_refused", "invalid_auth_request", "activation_pin", None),
    ]
    assert {line["ip"] for line in parsed(lines)} == {"198.51.100.23"}
    assert clean(lines, token, str(invitation_id), email, "135790")


def test_a_session_without_its_device_leaves_a_line(cast):
    from apps.accounts.models import Device
    from tests.support.ceremony import JSON

    client = cast.client("owner_a", ip="198.51.100.24")
    binding, session = client.cookies["device_binding"].value, client.cookies["techmerion_session"].value
    known = {"person": str(cast.owner_a.pk), "device": str(cast.devices["owner_a"].id)}
    with security_lines() as lines:
        del client.cookies["device_binding"]
        assert (
            client.get(cast.page(cast.A), headers=JSON).status_code == 401
        )  # a copied session, without its binding
        client.cookies["device_binding"] = PLANTED
        assert client.get(cast.page(cast.A), headers=JSON).status_code == 401
        client.cookies["device_binding"] = binding
        assert client.get(cast.page(cast.A), headers=JSON).status_code == 200  # well: no line
        Device.objects.filter(id=cast.devices["owner_a"].id).update(revoked_at=timezone_now())
        assert client.get(cast.page(cast.A), headers=JSON).status_code == 401  # its device locked
        assert (
            client.get(cast.page(cast.A), headers=JSON).status_code == 401
        )  # signed out by then: nothing to say
    assert [{k: v for k, v in line.items() if k != "at"} for line in parsed(lines)] == [
        {"event": "session_refused", "outcome": outcome, "route": "today", "ip": "198.51.100.24", **known}
        for outcome in ("device_binding_failed", "device_binding_failed", "device_revoked")
    ]
    assert clean(lines, binding, session, cast.owner_a.email, cast.A.afm, cast.A.name)


def timezone_now():
    from django.utils import timezone

    return timezone.now()


def test_a_refused_office_key_leaves_one_line_and_never_the_key(cast):
    from django.test import Client
    from apps.businesses.assistant import issue_key, revoke_key

    def made(scopes, networks=""):
        item, secret, _given = issue_key(
            cast.admin, cast.devices["admin"], "SYNTHETIC automation", scopes, 90, networks
        )
        return item, secret

    def call(secret, method="get", path="/api/office/", ip="198.51.100.25"):
        client = Client(REMOTE_ADDR=ip, HTTP_AUTHORIZATION="Bearer " + secret)
        return getattr(client, method)(path, content_type="application/json")

    reader, reader_secret = made(["clients:read"])
    fenced, fenced_secret = made(["clients:read"], "203.0.113.7")
    gone, gone_secret = made(["clients:read"])
    revoke_key(cast.admin, cast.devices["admin"], gone.id)
    with security_lines() as lines:
        assert call("tmk_" + PLANTED).status_code == 401  # no such key
        assert call(gone_secret).status_code == 401  # revoked
        assert call(fenced_secret).status_code == 403  # from another address than the ones it names
        assert (
            call(reader_secret, "post", "/api/office/messages/").status_code == 403
        )  # a scope it does not allow
        assert call(reader_secret).status_code == 200  # a key that works: no line
        assert Client(REMOTE_ADDR="198.51.100.25").get("/api/office/").status_code == 401  # no key sent
    assert [(line["event"], line["outcome"], line["route"], line.get("key")) for line in parsed(lines)] == [
        ("office_key_refused", "office_key_refused", "office_api_key", None),
        ("office_key_refused", "office_key_refused", "office_api_key", str(gone.id)),
        ("office_key_refused", "office_key_network", "office_api_key", str(fenced.id)),
        ("office_key_refused", "office_key_scope", "office_api_messages", str(reader.id)),
        ("office_key_refused", "office_key_refused", "office_api_key", None),
    ]
    assert {line["ip"] for line in parsed(lines)} == {"198.51.100.25"}
    assert clean(lines, reader_secret, fenced_secret, gone_secret, cast.A.afm)


def test_a_refused_service_key_leaves_one_line_and_never_the_key(cast):
    from django.test import Client
    from tests.support.world import worker_headers

    local, claim = Client(REMOTE_ADDR="127.0.0.1"), cast.page(cast.A, "internal/jobs/claim/")
    with security_lines() as lines:
        assert local.post(claim).status_code == 401  # no key
        assert local.post(claim, headers=worker_headers(PLANTED)).status_code == 401  # no such key
        assert (
            local.post(claim, headers=worker_headers(cast.publisher_token)).status_code == 401
        )  # another scope
        assert (
            local.post(
                cast.page(cast.B, "internal/jobs/claim/"), headers=worker_headers(cast.worker_token)
            ).status_code
            == 404
        )  # a client not on the key
        assert (
            Client(REMOTE_ADDR="203.0.113.9")
            .get("/internal/worker/businesses/", headers=worker_headers(cast.worker_token))
            .status_code
            == 403
        )
        assert (
            local.post(claim, headers=worker_headers(cast.worker_token)).status_code == 200
        )  # works: no line
    assert [
        (line["event"], line["outcome"], line["route"], line["ip"], line.get("key")) for line in parsed(lines)
    ] == [
        ("service_key_refused", "no_key", "worker_claim", "127.0.0.1", None),
        ("service_key_refused", "unknown_or_ended", "worker_claim", "127.0.0.1", None),
        ("service_key_refused", "scope_not_allowed", "worker_claim", "127.0.0.1", str(cast.publisher.id)),
        ("service_key_refused", "business_not_allowed", "worker_claim", "127.0.0.1", str(cast.worker.id)),
        ("service_key_refused", "private_worker_network_required", "worker_businesses", "203.0.113.9", None),
    ]
    assert clean(lines, cast.worker_token, cast.publisher_token, str(cast.A.id), str(cast.B.id))


def test_a_rate_limit_leaves_one_line_for_each_refusal_and_the_answers_stay(cast):
    from django.test import Client
    from tests.support.ceremony import Browser

    with security_lines() as lines:
        browser = Browser(ip="198.51.100.26")
        codes = [browser.sign_in("135790").status_code for _ in range(32)]
        assert codes == [401] * 30 + [429] * 2  # as before the log (test_device.py)
    events = [(line["event"], line["outcome"]) for line in parsed(lines)]
    assert events == [("sign_in_refused", "device_key_missing")] * 30 + [("rate_limited", "auth_ip")] * 2
    assert parsed(lines)[-1]["route"] == "login_pin" and parsed(lines)[-1]["ip"] == "198.51.100.26"
    with security_lines() as lines:
        wrong = Client(REMOTE_ADDR="198.51.100.27", HTTP_AUTHORIZATION="Bearer tmk_" + PLANTED)
        assert [wrong.get("/api/office/").status_code for _ in range(31)] == [401] * 30 + [429]
    events = [(line["event"], line["outcome"]) for line in parsed(lines)]
    assert events == [("office_key_refused", "office_key_refused")] * 30 + [
        ("rate_limited", "office_key_refused")
    ]
    assert clean(lines)


def test_a_line_takes_ids_only_as_numbers_or_uuids_and_never_changes_an_answer(settings):
    from django.test import RequestFactory
    from core.security_log import security_event

    request = RequestFactory(REMOTE_ADDR="198.51.100.28").post(
        "/auth/login/",
        headers={
            "cookie": "device_key=" + PLANTED,
            "authorization": "Bearer " + PLANTED,
            "x-real-ip": PLANTED,
            "user-agent": PLANTED,
        },
    )
    key = uuid.uuid4()
    with security_lines() as lines:
        security_event(
            request,
            "sign_in_refused",
            "Not a code: " + PLANTED,
            person="someone@example.test",
            device=PLANTED,
            key=key,
            other=True,
        )
        security_event(
            None, "sign_in_refused", "device_key_missing"
        )  # no request at all: nothing raised, no line
    assert [{k: v for k, v in line.items() if k != "at"} for line in parsed(lines)] == [
        {"event": "sign_in_refused", "outcome": "other", "route": "", "ip": "198.51.100.28", "key": str(key)}
    ]
    assert clean(lines, "someone@example.test")
    # In every mode the lines go to standard output alone, from INFO up (config/settings.py).
    logger = settings.LOGGING["loggers"]["techmerion.security"]
    assert logger == {"handlers": ["security"], "level": "INFO", "propagate": False}
    assert settings.LOGGING["handlers"]["security"]["stream"] == "ext://sys.stdout"
    live = logging.getLogger("techmerion.security")
    assert live.propagate is False and live.getEffectiveLevel() == logging.INFO and len(live.handlers) == 1


# Backup retention and streaming hashes (tools/backup.py) -----------------------------------------------------------


def test_backup_retention_validates_settings_and_groups_by_tag(monkeypatch):
    from tools import backup as mod

    for var in (
        "BACKUP_KEEP_DAILY",
        "BACKUP_KEEP_WEEKLY",
        "BACKUP_KEEP_MONTHLY",
        "BACKUP_KEEP_WITHIN",
        "BACKUP_PRUNE_OFFSITE",
        "OFFSITE_REPOSITORY",
        "OFFSITE_PASSWORD_FILE",
    ):
        monkeypatch.delenv(var, raising=False)
    assert mod.retention_args() == []
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: calls.append((cmd, kw)))
    assert mod.prune_backups() is False and calls == []

    for var, bad in (
        ("BACKUP_KEEP_DAILY", "0"),
        ("BACKUP_KEEP_DAILY", "-7"),
        ("BACKUP_KEEP_WEEKLY", "two"),
        ("BACKUP_KEEP_MONTHLY", "1.5"),
        ("BACKUP_KEEP_WITHIN", "30"),
        ("BACKUP_KEEP_WITHIN", "0d"),
        ("BACKUP_PRUNE_OFFSITE", "yes"),
    ):
        monkeypatch.setenv(var, bad)
        with pytest.raises(ValueError):
            mod.retention_args()
        monkeypatch.delenv(var)

    monkeypatch.setenv("BACKUP_KEEP_DAILY", "30")
    monkeypatch.setenv("BACKUP_KEEP_WEEKLY", "12")
    monkeypatch.setenv("BACKUP_KEEP_MONTHLY", "12")
    monkeypatch.setenv("BACKUP_KEEP_WITHIN", "90d")
    assert mod.retention_args() == [
        "--keep-daily",
        "30",
        "--keep-weekly",
        "12",
        "--keep-monthly",
        "12",
        "--keep-within",
        "90d",
    ]
    assert mod.prune_backups() is True
    assert [cmd for cmd, _kw in calls] == [
        [
            "restic",
            "forget",
            "--tag",
            "techmerion-daily",
            "--group-by",
            "tags",
            "--keep-daily",
            "30",
            "--keep-weekly",
            "12",
            "--keep-monthly",
            "12",
            "--keep-within",
            "90d",
            "--prune",
        ],
        ["restic", "check"],
    ]

    # Off-site pruning happens only when explicitly opted into alongside OFFSITE_REPOSITORY.
    calls.clear()
    monkeypatch.setenv("OFFSITE_REPOSITORY", "sftp:box:/one")
    monkeypatch.setenv("OFFSITE_PASSWORD_FILE", "/run/secrets/backup/offsite")
    assert mod.prune_backups() is True and len(calls) == 2
    calls.clear()
    monkeypatch.setenv("BACKUP_PRUNE_OFFSITE", "true")
    assert mod.prune_backups() is True and len(calls) == 4
    assert calls[2][1]["env"]["RESTIC_REPOSITORY"] == "sftp:box:/one"
    assert calls[3][0] == ["restic", "check"]


def test_backup_streaming_copy_and_hash_matches_sha256(tmp_path):
    import hashlib
    from tools import backup as mod

    src = tmp_path / "source.cipher"
    dst = tmp_path / "dest.cipher"
    payload = b"SYNTHETIC-CIPHERTEXT-BLOCK-" * 50_000  # > 1 MiB across chunks
    src.write_bytes(payload)
    expected = hashlib.sha256(payload).hexdigest()
    assert mod._copy_and_hash(src, dst) == expected
    assert dst.read_bytes() == payload
    assert mod._hash_file(dst) == expected


def test_e2e_stack_supports_external_ci_postgres_without_pgserver(monkeypatch, tmp_path):
    """CI's e2e-browser job installs requirements-test.lock (no pgserver) and runs PostgreSQL on 5432."""
    from tests.e2e import stack as e2e_stack

    monkeypatch.setenv("TECHMERION_E2E_EXTERNAL_PG", "1")
    monkeypatch.setenv("PGHOST", "127.0.0.1")
    monkeypatch.setenv("PGPORT", "5432")
    monkeypatch.setenv("PGPASSWORD", "app-pw")
    monkeypatch.setenv("PGOWNER_PASSWORD", "owner-pw")
    monkeypatch.setenv("PGWORKER_PASSWORD", "worker-pw")
    monkeypatch.setenv("DJANGO_SECRET_KEY", "s" * 50)
    monkeypatch.setenv("DATA_CURRENT_KEY", "v1")
    monkeypatch.setenv("DATA_KEYS_JSON", '{"v1": "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="}')
    monkeypatch.setattr(e2e_stack, "_dev_pg", lambda: pytest.fail("must not touch dev_postgres in CI"))

    s = e2e_stack.Stack(tmp_path / "run")
    app_env = s.env("app")
    owner_env = s.env("owner")
    worker_env = s.env("worker")
    assert (app_env["PGHOST"], app_env["PGPORT"], app_env["PGUSER"], app_env["PGPASSWORD"]) == (
        "127.0.0.1",
        "5432",
        "techmerion_app",
        "app-pw",
    )
    assert (owner_env["PGUSER"], owner_env["PGPASSWORD"]) == ("techmerion_owner", "owner-pw")
    assert (worker_env["PGUSER"], worker_env["PGPASSWORD"]) == ("techmerion_worker", "worker-pw")
    wf = (ROOT / ".github" / "workflows" / "quality.yml").read_text(encoding="utf-8")
    assert "TECHMERION_E2E_EXTERNAL_PG: '1'" in wf and "postgresql-client-17" in wf
    assert "python tests/e2e/run.py -p no:logging" in wf


def test_step_1_3_test_harness_traps_are_closed(monkeypatch, tmp_path):
    """Pytest.ini disables logging capture, dev_postgres verifies data_directory, and partial
    browser runs write axe.json under .runtime/e2e/ instead of overwriting docs/evidence/e2e/axe.json."""
    import subprocess
    from types import SimpleNamespace
    from tools import dev_postgres
    from tests.e2e import browser as e2e_browser, conftest as e2e_conftest

    # (a) pytest.ini disables pytest's logging plugin by default so plain runs match CI / release_check.
    ini = (ROOT / "pytest.ini").read_text(encoding="utf-8")
    assert "-p no:logging" in ini

    # (b) dev_postgres refuses a cluster whose data_directory is another checkout's .runtime/pg.
    own = tmp_path / "this-checkout" / ".runtime" / "pg"
    other = tmp_path / "other-checkout" / ".runtime" / "pg"
    own.mkdir(parents=True)
    other.mkdir(parents=True)
    monkeypatch.setattr(dev_postgres, "DATA", own)
    monkeypatch.setattr(dev_postgres, "bin_dir", lambda: tmp_path)

    def fake_run_ok(*_a, **_kw):
        return SimpleNamespace(returncode=0, stdout=own.as_posix() + "\n", stderr="")

    monkeypatch.setattr(dev_postgres.subprocess, "run", fake_run_ok)
    assert dev_postgres.verify_own_cluster("15440") == own.as_posix()

    def fake_run_other(*_a, **_kw):
        return SimpleNamespace(returncode=0, stdout=other.as_posix() + "\n", stderr="")

    monkeypatch.setattr(dev_postgres.subprocess, "run", fake_run_other)
    with pytest.raises(SystemExit) as refused:
        dev_postgres.verify_own_cluster("15432")
    assert "Refusing PostgreSQL" in str(refused.value)

    def fake_run_down(*_a, **_kw):
        return SimpleNamespace(returncode=2, stdout="", stderr="connection refused")

    monkeypatch.setattr(dev_postgres.subprocess, "run", fake_run_down)
    with pytest.raises(SystemExit) as down:
        dev_postgres.verify_own_cluster("15440")
    assert "No PostgreSQL server" in str(down.value)

    # (c) Partial or non-release browser runs never overwrite tracked docs/evidence/e2e/axe.json.
    tracked_axe = e2e_browser.EVIDENCE / "axe.json"
    before = tracked_axe.read_bytes() if tracked_axe.exists() else None
    all_files = sorted((ROOT / "tests" / "e2e").glob("test_*.py"))
    full_items = [SimpleNamespace(path=p) for p in all_files]
    partial_items = [SimpleNamespace(path=all_files[0])]

    def make_req(items, keyword="", markexpr=""):
        return SimpleNamespace(
            config=SimpleNamespace(option=SimpleNamespace(keyword=keyword, markexpr=markexpr)),
            session=SimpleNamespace(items=items),
        )

    monkeypatch.setattr(e2e_conftest, "RELEASE", False)
    assert not e2e_conftest._is_full_release_run(make_req(full_items))
    monkeypatch.setattr(e2e_conftest, "RELEASE", True)
    assert e2e_conftest._is_full_release_run(make_req(full_items))
    assert not e2e_conftest._is_full_release_run(make_req(partial_items))
    assert not e2e_conftest._is_full_release_run(make_req(full_items, keyword="j02"))
    assert not e2e_conftest._is_full_release_run(make_req(full_items, markexpr="slow"))

    partial_out = tmp_path / "run" / "axe.json"
    ev = e2e_browser.Evidence(axe_path=partial_out)
    ev.pages = 1
    ev.checks = 2
    assert ev.save() == []
    assert json.loads(partial_out.read_text(encoding="utf-8"))["pages_shot"] == 1
    assert (tracked_axe.read_bytes() if tracked_axe.exists() else None) == before
    assert isinstance(subprocess.CompletedProcess([], 0), subprocess.CompletedProcess)


@pytest.mark.parametrize(
    "mode,businesses,expected",
    [
        ("production", 0, []),
        ("production", 1, ["worker_credential_missing"]),
        ("test", 1, []),
        ("local", 1, []),
    ],
)
def test_ops_report_requires_the_first_worker_only_for_active_production(
    settings, monkeypatch, mode, businesses, expected
):
    from django.utils import timezone
    from apps.accounts.models import ServiceCredential
    from apps.businesses.management.commands import ops_report

    settings.MODE = mode
    settings.AI_KINDS = {"publication_check"}
    monkeypatch.setattr(ServiceCredential.objects, "only", lambda *fields: [])
    report = quiet_ops_report()
    report.update(businesses=businesses, worker=ops_report.worker_status(timezone.now()))
    alerts = ops_report.evaluate(report)
    assert alerts == expected
    assert ops_report.server_alerts(alerts) == expected


def test_ops_report_warns_on_worker_credential_expiry_and_silence(cast, monkeypatch):
    """ops_report warns 7 days before an active AI worker credential
    expires, alerts immediately when no active credential remains, and tracks throttled last_seen_at so a silent
    worker is detected within 30 minutes."""
    from datetime import timedelta
    from django.test import Client
    from django.utils import timezone
    import core.directory
    from apps.accounts.models import ServiceCredential
    from apps.businesses.management.commands import ops_report
    from core import heartbeat
    from tests.support.world import worker_headers

    monkeypatch.setattr(heartbeat, "beat", lambda name, ok=True: True)
    monkeypatch.setattr(core.directory, "active_business_ids", lambda: [cast.A.id])
    monkeypatch.setattr(ops_report, "queue_head_minutes", lambda now: 0)
    monkeypatch.setattr(ops_report, "heartbeat_minutes", lambda: {"sweep": 2, "backup": 700})

    def run_alerts():
        out = io.StringIO()
        try:
            call_command("ops_report", stdout=out)
            code = 0
        except SystemExit as stopped:
            code = stopped.code
        return code, json.loads(out.getvalue())["alerts"]

    # Committed race-test credentials remain in the shared test DB; isolate this test to cast.worker.
    ServiceCredential.objects.exclude(id=cast.worker.id).update(revoked_at=timezone.now())

    # 30-day worker credential that has never checked in yet: clean.
    assert run_alerts() == (0, [])

    # Authenticated poll records last_seen_at (and throttles within 5 minutes).
    hub = Client(REMOTE_ADDR="127.0.0.1")
    resp = hub.get("/internal/worker/businesses/", headers=worker_headers(cast.worker_token))
    assert resp.status_code == 200
    cast.worker.refresh_from_db()
    first_seen = cast.worker.last_seen_at
    assert first_seen is not None
    assert (
        hub.get("/internal/worker/businesses/", headers=worker_headers(cast.worker_token)).status_code == 200
    )
    cast.worker.refresh_from_db()
    assert cast.worker.last_seen_at == first_seen  # throttled
    assert run_alerts() == (0, [])

    # Silent worker (> 30 minutes): alerts.
    ServiceCredential.objects.filter(id=cast.worker.id).update(
        last_seen_at=timezone.now() - timedelta(minutes=35)
    )
    code, alerts = run_alerts()
    assert code == 2 and "worker_silent_minutes>30" in alerts

    # Back online, but expiring within 7 days: warns.
    ServiceCredential.objects.filter(id=cast.worker.id).update(
        last_seen_at=timezone.now(), expires_at=timezone.now() + timedelta(days=5)
    )
    code, alerts = run_alerts()
    assert code == 2 and any(a.startswith("worker_credential_expiring_hours=") for a in alerts)

    # Expired credential: alerts distinctly.
    ServiceCredential.objects.filter(id=cast.worker.id).update(
        expires_at=timezone.now() - timedelta(minutes=1)
    )
    code, alerts = run_alerts()
    assert code == 2 and "worker_credential_expired" in alerts
