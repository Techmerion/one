"""The web process's budget for file work. The numbers are explained where they live: config/settings.py,
FILE_MEMORY_BUDGET.

A large upload, download or ZIP holds memory several times its size for as long as it is answered. Before the work
starts it reserves what it is expected to take. When the budget is spent the request waits a few seconds for room, and
is then answered 503 with Retry-After in words a person can act on, rather than the container being killed for memory
with everybody's requests in it.

The budget is this process's. The web container runs ONE gunicorn process with threads (deploy/compose.production.yml,
deploy/compose.production.yml), so it is the container's; a second process would have a budget of its own.

A reservation belongs to the request this thread is answering and ends with it: at request_finished the answer has been
sent and the bytes and the request's temporary files are gone. One left behind by an answer that was never closed is
given back when the thread starts its next request. Only the middleware and views reserve: background jobs and commands
read storage without it, in containers of their own."""

import threading
from django.conf import settings
from django.core.signals import request_finished, request_started
from .errors import DomainError

BUSY = "Ο διακομιστής εξυπηρετεί αυτή τη στιγμή άλλα μεγάλα αρχεία. Δοκιμάστε ξανά σε λίγα δευτερόλεπτα."
SMALL = (
    1024 * 1024
)  # a megabyte or less is not counted: a page of such requests on every thread fits in the margin
WAIT = 10.0  # seconds a request waits for room before it is refused; two large files rarely take longer
WAITERS = (
    2  # how many may wait at once: each one holds a thread, and the rest must stay free for ordinary pages
)
RETRY_AFTER = 10  # seconds, said with the 503


class Busy(DomainError):
    def __init__(self):
        super().__init__("server_busy", BUSY, 503)
        self.retry_after = RETRY_AFTER


class Budget:
    """Bytes of memory that file work holds now, as reserved. One request alone always goes ahead, however large: a
    budget set below the largest single request slows the others down, it never refuses that one for ever."""

    def __init__(self):
        self._room = threading.Condition()
        self.used = 0
        self.waiting = 0

    def take(self, amount, own=0):
        """`own`: what the asking request already holds, so that it is not taken for somebody else's."""

        def fits():
            return self.used + amount <= settings.FILE_MEMORY_BUDGET or self.used <= own

        with self._room:
            if not fits():
                if self.waiting >= WAITERS or WAIT <= 0:
                    raise Busy()
                self.waiting += 1
                try:
                    if not self._room.wait_for(fits, WAIT):
                        raise Busy()
                finally:
                    self.waiting -= 1
            self.used += amount

    def give(self, amount):
        with self._room:
            self.used -= amount
            self._room.notify_all()


BUDGET = Budget()
_mine = threading.local()  # what the request on this thread holds


def reserve(amount):
    held = getattr(_mine, "held", 0)
    BUDGET.take(amount, held)
    _mine.held = held + amount


def release(**_signal):
    held = getattr(_mine, "held", 0)
    if held:
        _mine.held = 0
        BUDGET.give(held)


request_started.connect(release, dispatch_uid="file-budget-stale")
request_finished.connect(release, dispatch_uid="file-budget-done")


# What each kind of work takes, from the copies it makes (apps/documents/storage.py,
# documents.services.bank_pack_build; tests/rules/test_capacity.py holds them to it).


def for_upload(length):
    """A request body of `length` bytes: Django's temporary file (in /tmp, which is memory in the container), the plain
    bytes and the envelope. Reserved before the body is read (core.middleware.FileBudget)."""
    if length > SMALL:
        reserve(3 * length)


def for_download(size):
    """One stored file of `size` bytes: its envelope and the plain bytes while it is opened, the plain bytes until they
    are sent."""
    if size > SMALL:
        reserve(2 * size)


def for_pack(sizes):
    """A ZIP of files of these sizes: the ZIP as it grows, and the file in hand twice while it is read."""
    sizes = list(sizes)
    if sum(sizes) > SMALL:
        reserve(sum(sizes) + max(sizes))


def busy_page(request, busy, business_id=None):
    """For a browser that came here by a link or a form of its own (a download, the ZIP): the words on a page, not as a
    JSON object. Everything else gets core.http.failure's JSON, whose `message` the app's own forms show."""
    from django.shortcuts import render

    response = render(
        request,
        "busy.html",
        {"section": "login", "message": busy.message, "back": f"/b/{business_id}/" if business_id else "/"},
        status=busy.status,
    )
    response["Retry-After"] = str(busy.retry_after)
    return response
