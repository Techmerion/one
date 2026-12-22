"""TENANT-01 on threads. The web server answers on eight threads of one process (gunicorn's gthread worker,
deploy/compose.production.yml), where it answered on two processes of one thread each. What keeps one client's rows
from another's must therefore hold per thread:

  the scope the ORM filters by is a ContextVar, and every thread has its own context;
  the database connection is Django's, one per thread, never handed to another;
  the tenant the database enforces (row-level security) is set with set_config(..., true), which lasts for that
  connection's transaction only, so a connection kept for the thread's next request carries nothing over.

Here threads are inside different businesses at the same moment, and each sees its own and leaves nothing behind."""

import threading
import pytest
from django.db import connection
from core.errors import MissingTenant
from core.tenancy import current_scope, tenant_context
from apps.businesses.models import Business
from apps.documents.models import Document
from tests.support.content import stored
from .conftest import Worker

pytestmark = pytest.mark.race


def setting():
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT current_setting('app.business_id', true), current_setting('app.actor_id', true), "
            "pg_backend_pid()"
        )
        return cursor.fetchone()


def scope():
    try:
        return current_scope().business_id
    except MissingTenant:
        return None


def rows_of(business):
    with connection.cursor() as cursor:  # straight SQL: only row-level security stands between it and the row
        cursor.execute("SELECT count(*) FROM documents_document WHERE business_id = %s", [str(business.id)])
        return cursor.fetchone()[0]


def test_threads_inside_different_businesses_each_see_only_their_own(cast):
    stored(cast.A, "synthetic-a.txt", b"SYNTHETIC of A")
    stored(cast.B, "synthetic-b.txt", b"SYNTHETIC of B")
    together = threading.Barrier(2, timeout=30)

    def inside(mine, other, actor):
        seen = {"before": (setting()[:2], scope())}
        with tenant_context(mine.id, actor.pk):
            together.wait()  # both threads are inside their own business now
            seen["scope"] = current_scope().business_id
            seen["sql"], seen["pid"] = setting()[:2], setting()[2]
            seen["orm"] = set(Document.objects.values_list("business_id", flat=True))
            seen["unscoped"] = set(
                Document.unscoped.values_list("business_id", flat=True)
            )  # the database's own rule
            seen["businesses"] = set(Business.objects.values_list("id", flat=True))
            seen["rows"] = (rows_of(mine), rows_of(other))
            together.wait()  # and after the other thread has asked its questions
            seen["still"] = (current_scope().business_id, setting()[:2])
        # The same thread on the same connection, as its next request finds it.
        seen["after"] = (setting()[:2], scope(), setting()[2], rows_of(mine))
        return seen

    a = Worker(lambda: inside(cast.A, cast.B, cast.owner_a))
    b = Worker(lambda: inside(cast.B, cast.A, cast.owner_b))
    a.start()
    b.start()
    for worker, mine, actor in ((a.outcome(), cast.A, cast.owner_a), (b.outcome(), cast.B, cast.owner_b)):
        assert worker.error is None, worker.error
        seen = worker.result
        assert seen["before"] == ((None, None), None) or seen["before"] == (("", ""), None)
        assert seen["scope"] == mine.id and seen["sql"] == (str(mine.id), str(actor.pk))
        assert seen["orm"] == {mine.id} and seen["unscoped"] == {mine.id} and seen["businesses"] == {mine.id}
        assert seen["rows"] == (1, 0)
        assert seen["still"] == (mine.id, (str(mine.id), str(actor.pk)))
        settings_after, scope_after, pid_after, rows_after = seen["after"]
        assert settings_after == ("", "") and scope_after is None and rows_after == 0
        assert pid_after == seen["pid"]  # it was the same connection that had the tenant, and has none now
    assert a.result["pid"] != b.result["pid"]


def test_pages_of_two_businesses_asked_on_eight_threads_at_once_never_mix(cast):
    stored(cast.A, "synthetic-only-a.txt", b"SYNTHETIC of A", published=True, source="staff")
    stored(cast.B, "synthetic-only-b.txt", b"SYNTHETIC of B", published=True, source="staff")
    start = threading.Barrier(8, timeout=30)
    plan = {
        "owner_a": (cast.A, cast.B, "synthetic-only-a.txt", "synthetic-only-b.txt"),
        "owner_b": (cast.B, cast.A, "synthetic-only-b.txt", "synthetic-only-a.txt"),
    }

    def visitor(who):
        mine, other, own_file, other_file = plan[who]
        client = cast.client(who)
        start.wait()
        seen = []
        for _round in range(6):
            page = client.get(cast.page(mine, "documents/"))
            text = page.content.decode()
            seen.append(
                (
                    page.status_code,
                    mine.name in text,
                    own_file in text,
                    other.name in text,
                    other_file in text,
                    client.get(cast.page(other, "documents/")).status_code,
                    setting()[:2],
                    scope(),
                )
            )
        return seen

    workers = [Worker(lambda who=who: visitor(who)) for who in ("owner_a", "owner_b") * 4]
    for worker in workers:
        worker.start()
    for worker in workers:
        assert worker.outcome(60).error is None, worker.error
        assert worker.result == [(200, True, True, False, False, 404, ("", ""), None)] * 6
