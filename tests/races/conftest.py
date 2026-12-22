"""Races: committed rows and one PostgreSQL connection per thread, as the runtime role. Nothing is rolled back (that
role may neither truncate tables nor delete audit rows), so each test builds its own cast with fresh ids and leaves it
in the disposable test database, where no other test can see it."""

import threading
import time
import pytest
from django.db import connection, connections


@pytest.fixture
def cast(django_db_setup, django_db_blocker):
    """The usual cast, committed."""
    with django_db_blocker.unblock():
        from tests.support.world import build

        yield build()
        connections.close_all()


def waiting_on_locks(count=1, timeout=10.0):
    """Wait until `count` other connections of this role wait on a lock; fail if they never do."""
    if not lock_waiters(count, timeout):
        raise AssertionError("expected a connection to wait on a lock")


def lock_waiters(count=1, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_stat_clear_snapshot()")  # activity is otherwise cached per transaction
            cursor.execute(
                "SELECT count(*) FROM pg_stat_activity WHERE usename = current_user "
                "AND wait_event_type = 'Lock' AND pid <> pg_backend_pid()"
            )
            if cursor.fetchone()[0] >= count:
                return True
        time.sleep(0.05)
    return False


class Worker(threading.Thread):
    """Runs `fn` on its own thread, so on its own database connection, and keeps its result or exception."""

    def __init__(self, fn):
        super().__init__(daemon=True)
        self.fn, self.result, self.error = fn, None, None

    def run(self):
        try:
            self.result = self.fn()
        except BaseException as error:  # reported by the test
            self.error = error
        finally:
            connection.close()

    def outcome(self, timeout=30):
        self.join(timeout)
        assert not self.is_alive(), "the thread did not finish (a deadlock?)"
        return self

    def settled(self, waiters=1, timeout=20):
        """Finished, or waiting on a lock another thread holds (with `waiters` connections waiting in all)."""
        deadline = time.monotonic() + timeout
        while self.is_alive() and time.monotonic() < deadline:
            if lock_waiters(waiters, 0.2):
                return
        assert time.monotonic() < deadline, "the thread neither finished nor waited on a lock"
