"""What waits for each member of staff at each client, as numbers (OfficeDigest), so the office's start page reads one
row per client instead of entering every client (the server has two web workers, and a page that entered each client
held one for half a minute).

Counted inside the client's own space, with each person's rights there, by the pages' own rules: an alert by its
subject's rights (alert_rights), a task as the office inbox shows it (shows_task), a deadline by tasks and payroll
(obligations.visible), a report by its deliverable's right. Once per distinct set of rights, however many people hold
it. Counted again after every change made through a client's pages or the office's systems (core/http.py), on every
sweep pass (what time and background work change: a deadline running late, a scan finishing), and before showing a
row counted with other rights than the person holds now (core/office.py)."""

from datetime import timedelta
from django.utils import timezone
from core.policy import OFFICE
from core.tenancy import current_scope

FIELDS = (
    "alerts",
    "tasks",
    "ready",
    "checking",
    "office",
    "late",
    "soon",
    "activated",
    "pending",
    "lapsed",
    "requests_open",
    "requests_late",
    "requests_answered",
    "security",
    "unopened",
    "unopened_until",
)
SOON = timedelta(days=7)
# The sweep counts a client again once its numbers are this old: what changes by itself (a deadline running late, an
# invitation expiring) shows within it. Every change through the client's pages is counted at once.
EVERY = timedelta(minutes=5)


class _Staff:
    """A member of staff with these rights, as the inbox's rule reads one (messaging.shows_task)."""

    role = "staff"

    def __init__(self, rights):
        self.rights = rights


def counts(signatures, now=None):
    """Inside a client's tenant context: {rights: {field: number}} for each set of rights (frozensets)."""
    from apps.businesses.models import Membership, OfficeAlert
    from apps.businesses.services import alerts_rights
    from apps.documents.unopened import files as unopened_files, shown
    from apps.messaging.models import Task
    from apps.messaging.services import shows_task
    from apps.obligations.document_requests import tally, waiting
    from apps.obligations.models import Obligation
    from apps.publishing.models import Submission
    from core.office import live_people, waiting_links

    now = now or timezone.now()
    open_alerts = list(OfficeAlert.objects.filter(resolved_at__isnull=True))
    alerts = alerts_rights(open_alerts)
    failed_ai = {
        a.subject_id for a in open_alerts if a.kind == "publication_stalled" and a.detail == "dgx_failed"
    }
    # Only what shows_task reads: a report's text is up to a million characters, and this runs after every change.
    tasks = list(
        Task.objects.select_related("message", "message__document", "document")
        .defer("message__body_enc", "document__text_enc", "message__document__text_enc")
        .exclude(status__in=["answered", "closed"])
    )
    deadlines = list(
        Obligation.objects.filter(status__in=["open", "received"]).values_list("status", "right", "due_at")
    )
    reports = list(
        Submission.objects.filter(status__in=["ready", "received", "awaiting_ai"]).values_list(
            "id", "status", "deliverable__right"
        )
    )
    # The client's own people: activated means a live device that opens this business (as on the client's page).
    live = live_people()
    clients = set(
        Membership.objects.filter(active=True).exclude(role__in=OFFICE).values_list("person_id", flat=True)
    )
    pending, lapsed = waiting_links(current_scope().business_id, live, now=now)
    access = {"activated": len(clients & live), "pending": len(pending), "lapsed": len(lapsed)}
    asked = tally(
        waiting(), now
    )  # documents asked for: the tasks right opens them, as it opens the deadlines
    unasked = dict.fromkeys(asked, 0)
    from apps.notifications.security import recent

    access["security"] = recent(
        now
    )  # changes to who opens the client, last 7 days: as people are, for every right
    unopened = unopened_files()  # the office's files nobody at the client opened yet, soonest to leave first
    result = {}
    for rights in signatures:
        staff = _Staff(rights)
        dated = [
            (status, due)
            for status, right, due in deadlines
            if "tasks" in rights and (right != "payroll" or "payroll" in rights)
        ]
        result[rights] = {
            "alerts": sum(1 for needed in alerts if needed <= rights),
            "tasks": sum(1 for task in tasks if shows_task(staff, None, task)) if "messages" in rights else 0,
            "ready": sum(1 for _sid, status, right in reports if status == "ready" and right in rights),
            "checking": sum(
                1
                for sid, status, right in reports
                if status != "ready"
                and right in rights
                and not (status == "awaiting_ai" and sid in failed_ai)
            ),
            "office": sum(1 for status, _due in dated if status == "received"),
            "late": sum(1 for status, due in dated if status == "open" and due < now),
            "soon": sum(1 for status, due in dated if status == "open" and now <= due < now + SOON),
            **access,
            **(asked if "tasks" in rights else unasked),
            **_unopened(shown(unopened, rights)),
        }
    return result


def _unopened(files):
    """How many of the office's files this person opens nobody at the client opened, and when the first leaves."""
    return {"unopened": len(files), "unopened_until": files[0].until if files else None}


def refresh(now=None):
    """Inside a client's tenant context: count again for every member of staff there and drop the rows of people who
    no longer handle it. One upsert, in person order, so two refreshes of one client never deadlock."""
    from apps.businesses.models import Membership, OfficeDigest

    now = now or timezone.now()
    staff = sorted(Membership.objects.filter(active=True, role__in=OFFICE).values_list("person_id", "rights"))
    OfficeDigest.objects.exclude(person_id__in=[person for person, _rights in staff]).delete()
    if not staff:
        return
    numbers = counts({frozenset(rights) for _person, rights in staff}, now)
    business = current_scope().business_id
    OfficeDigest.objects.bulk_create(
        [
            OfficeDigest(
                business_id=business,
                person_id=person,
                rights=sorted(set(rights)),
                counted_at=now,
                **numbers[frozenset(rights)],
            )
            for person, rights in staff
        ],
        update_conflicts=True,
        unique_fields=["business", "person"],
        update_fields=["rights", "counted_at", "updated_at", *FIELDS],
    )


def due(now=None):
    """Inside a client's tenant context: whether the sweep should count again (no numbers newer than EVERY)."""
    from apps.businesses.models import OfficeDigest

    now = now or timezone.now()
    return not OfficeDigest.objects.filter(counted_at__gt=now - EVERY).exists()


def member_counted(person_id, rights):
    """Inside a client's tenant context, after one member of staff's membership there changed: their row alone, copied
    from a colleague's counted with the same rights within EVERY (the numbers depend on the rights only), else everyone
    counted again. Adding a member of staff to every client copies one row per client instead of counting each."""
    from apps.businesses.models import OfficeDigest

    rights = sorted(set(rights))
    same = (
        OfficeDigest.objects.filter(rights=rights, counted_at__gt=timezone.now() - EVERY)
        .exclude(person_id=person_id)
        .first()
    )
    if same is None:
        return refresh()
    OfficeDigest.objects.update_or_create(
        person_id=person_id,
        defaults={
            "rights": rights,
            "counted_at": same.counted_at,
            **{field: getattr(same, field) for field in FIELDS},
        },
    )


def security_counted():
    """Inside a client's tenant context, after a change to who opens it that no full count follows (a member of staff
    given the client, or what they see there changed): every row's count of changes at once, the same for every right.
    One count on its own index and one update, so giving a member of staff every client stays cheap."""
    from apps.businesses.models import OfficeDigest
    from apps.notifications.security import recent

    OfficeDigest.objects.update(security=recent())


def _quietly(count, *args):
    """A count at the end of a change, in its own savepoint: counting never undoes the change it follows. A failure is
    logged without content and left to the next sweep pass. Whether it counted: the sweep counts a failure."""
    import logging
    from django.db import transaction

    try:
        with transaction.atomic():
            count(*args)
    except Exception as exc:
        logging.getLogger("techmerion.digest").warning("Office counts not refreshed: %s", type(exc).__name__)
        return False
    return True


def refresh_after_change():
    return _quietly(refresh)


def member_changed(person_id, rights):
    _quietly(member_counted, person_id, rights)


def security_changed():
    _quietly(security_counted)
