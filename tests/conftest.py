"""Shared setup. Every test runs against the real PostgreSQL test database as the runtime role (not the owner, no
BYPASSRLS, row-level security forced), inside a transaction that is rolled back afterwards. Files go to a temporary
directory, mail stays in memory, the virus scanner is a stand-in and background jobs are recorded instead of sent.
Nothing here reaches the network.

    python tools/dev_postgres.py start && python tools/dev_postgres.py migrate
    python tools/dev_postgres.py run python -m pytest tests -q
"""

import pytest
from django.db import connection

MALWARE_MARKER = b"SYNTHETIC-MALWARE-SIGNATURE-FOR-TESTS"


@pytest.fixture(scope="session")
def django_db_setup(django_db_blocker):
    """The test database is provisioned and migrated beforehand by the owner role (dev_postgres.py migrate, or CI);
    pytest never creates it, and never with a privileged role."""
    with django_db_blocker.unblock():
        assert connection.vendor == "postgresql"
        assert connection.settings_dict["NAME"].startswith("test_"), (
            "never run the suite against a real database"
        )
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT current_user, rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user"
            )
            role, superuser, bypass = cursor.fetchone()
            assert not superuser and not bypass, "the suite runs as the runtime role"
            cursor.execute(
                "SELECT pg_get_userbyid(relowner), relrowsecurity, relforcerowsecurity FROM pg_class "
                "WHERE relname = 'documents_document'"
            )
            owner, enabled, forced = cursor.fetchone()
            assert owner != role and enabled and forced, "row-level security must bind the runtime role"
    yield


class Scanner:
    """Stands in for apps.documents.clamav.Scanner. `mode`: "ok" (the verdict follows the content), "down" (no
    connection) or "error" (clamd answers with an error)."""

    def __init__(self):
        self.mode = "ok"
        self.scanned = []

    def __call__(self, host=None, port=None, timeout=None):
        return self

    def instream(self, stream):
        data = stream.read()
        self.scanned.append(data)
        if self.mode == "down":
            raise ConnectionRefusedError("synthetic scanner is down")
        if self.mode == "error":
            return {"stream": ("ERROR", "synthetic failure")}
        return {"stream": ("FOUND", "Synthetic.Test.Signature") if MALWARE_MARKER in data else ("OK", None)}


class Jobs:
    """Records what the app hands to the job queue (core.queue.defer_reliably) and runs it on request, in order,
    including work those jobs queue in turn."""

    def __init__(self):
        self.waiting = []
        self.done = []

    def defer(self, task, lock=None, **kwargs):
        self.waiting.append((task, lock, kwargs))

    @staticmethod
    def short(task):
        return getattr(task, "name", getattr(task, "__name__", repr(task))).rsplit(".", 1)[-1]

    def names(self):
        return [self.short(task) for task, _lock, _kw in self.waiting]

    def run(self, only=None):
        ran = 0
        while True:
            pending = [job for job in self.waiting if only is None or self.short(job[0]) == only]
            if not pending:
                return ran
            job = pending[0]
            self.waiting.remove(job)
            task, _lock, kwargs = job
            task(**kwargs)  # Procrastinate's Task.__call__ runs the function itself, here and now
            self.done.append(job)
            ran += 1


@pytest.fixture
def scanner():
    return Scanner()


@pytest.fixture
def jobs():
    return Jobs()


@pytest.fixture(autouse=True)
def isolated(settings, tmp_path, monkeypatch, scanner, jobs):
    settings.STORAGES = {
        "default": {
            "BACKEND": "django.core.files.storage.FileSystemStorage",
            "OPTIONS": {"location": str(tmp_path / "ciphertext")},
        },
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    }
    settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
    settings.RELAY_PURGE = False
    # A device's PIN record costs half a second with the shipped hasher (scrypt) and the cast makes many devices:
    # a quick one here. The shipped one has its own test (test_the_pin_is_kept_as_djangos_own_password_record) and
    # runs in the browser journeys.
    settings.PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]
    from core.runtime import crypto

    crypto.cache_clear()
    from apps.documents import clamav

    monkeypatch.setattr(clamav, "Scanner", scanner)
    import core.queue
    from apps.businesses.management.commands import sweep

    monkeypatch.setattr(core.queue, "defer_reliably", jobs.defer)
    monkeypatch.setattr(sweep, "defer_reliably", jobs.defer)  # imported by name there
    yield
    crypto.cache_clear()


@pytest.fixture
def cast(db):
    from tests.support.world import build

    return build()
