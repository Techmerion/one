"""DEADLINES-01..05: the office sends deadlines and messages easily, and the client hears of them clearly. A deadline
is announced when it is added, then reminded on the days before it the office chose, 14, 7 and 2 by default, never on
its day or after it unless the office asks: a deadline that lapses undone is told to the office, which calls or writes
to the client. The office sends one deadline or one message to many clients at once, or its own script adds deadlines,
each once. The client's notices are listed by kind and can all be marked read at once."""

import json
import uuid
from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo
import pytest
from django.test import Client
from django.utils import timezone
from apps.audit.models import AuditEvent
from apps.audit.services import lock_audit_chain
from apps.notifications.models import Notification
from apps.obligations.models import Obligation
from apps.businesses.models import Firm, FirmEvent, Membership, OfficeAlert
from apps.businesses.services import scan_for_alerts
from apps.obligations.services import (
    LAPSED_NOTICE,
    PAYMENT_NOTICE,
    REOPENED_NOTICE,
    create_obligation,
    reminder_days,
    reminder_notice,
    reminder_stages,
    reminders,
)
from core.errors import DomainError
from core.office import COMPOSED_NOTICE
from core.tenancy import tenant_context
from tests.support import world
from tests.support.acts import flags, post
from tests.support.ceremony import JSON

ATHENS = ZoneInfo("Europe/Athens")
RF = "RF18 5390 0754 7034"  # synthetic, with a valid ISO 11649 check
# A script's own name for a payment, kept out of the dicts below so that Gitleaks does not take it for an API key.
VAT_OCTOBER = "SYNTHETIC-vat-2026-10"
# The page's name for one send to many clients (static/app.js), kept out of the calls below for the same reason.
ONE_SEND = "6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b"


def athens(day, hour=9, minute=0):
    return datetime.fromisoformat(day).replace(hour=hour, minute=minute, tzinfo=ATHENS)


def at(monkeypatch, moment):
    """The server's clock, in UTC as it runs."""
    monkeypatch.setattr(timezone, "now", lambda: moment.astimezone(ZoneInfo("UTC")))


def added(cast, due_date, **data):
    with tenant_context(cast.A.id):
        lock_audit_chain()
        return create_obligation(
            {"title": "SYNTHETIC", "action_text": "SYNTHETIC", "due_date": due_date, **data}, cast.admin
        )[0]


def sweep(cast):
    with tenant_context(cast.A.id):
        lock_audit_chain()
        return reminders()


def keys(cast, item, who="owner_a"):
    with tenant_context(cast.A.id):
        return set(
            Notification.objects.filter(
                obligation=item, recipient=cast.people[who], channel="inapp"
            ).values_list("event_key", flat=True)
        )


def compose(cast, who="admin", clients=("A", "B"), **data):
    fields = {
        "kind": "deadline",
        "title": "SYNTHETIC deadline",
        "action_text": "SYNTHETIC instructions",
        "due_date": (timezone.localdate() + timedelta(days=10)).isoformat(),
        **data,
    }
    return cast.client(who).post(
        "/office/send/",
        {**fields, "clients": [str(getattr(cast, c).id) for c in clients]},
        content_type="application/json",
        headers=JSON,
    )


def api(cast, data, token=None, business=None):
    return Client(REMOTE_ADDR="127.0.0.1").post(
        cast.page(business or cast.A, "api/obligations/"),
        data,
        content_type="application/json",
        headers=world.worker_headers(token or cast.calendar_token),
    )


# DEADLINES-01: on the days the office chose, 14, 7 and 2 before by default; never after; never daily
# ------------------


@pytest.mark.parametrize(
    "due,stages",
    [
        ("2026-11-13", ["2026-10-30", "2026-11-06", "2026-11-11"]),  # a Friday
        (
            "2026-11-17",
            ["2026-11-03", "2026-11-10", "2026-11-13"],
        ),  # a Tuesday: two days before is a Sunday, so the Friday
        (
            "2026-12-28",
            ["2026-12-14", "2026-12-21", "2026-12-24"],
        ),  # a Monday: two days before is the 26th, then Christmas
        (
            "2026-10-30",
            ["2026-10-16", "2026-10-23", "2026-10-27"],
        ),  # a Friday: two days before is the 28 October holiday
    ],
)
def test_a_deadline_is_reminded_two_weeks_one_week_and_two_days_before(due, stages):
    assert reminder_stages(athens(due, 23, 59)) == [athens(day) for day in stages]


def test_the_office_may_remind_on_any_days_and_on_the_day_itself_an_hour_before_an_early_deadline():
    assert reminder_stages(athens("2026-11-13", 23, 59), [3, 2]) == [
        athens("2026-11-10"),
        athens("2026-11-11"),
    ]
    assert reminder_stages(athens("2026-11-16", 23, 59), [3, 2]) == [
        athens("2026-11-13")
    ]  # a Saturday and a Sunday
    assert reminder_stages(athens("2026-11-13", 8), [0]) == [athens("2026-11-13", 7)]
    assert reminder_stages(athens("2026-11-13", 23, 59), []) == []


@pytest.mark.parametrize(
    "given,days",
    [
        ("14, 7, 2", [14, 7, 2]),
        ([2, "7", 14, 7], [14, 7, 2]),
        ("0", [0]),
        ("", []),
        ([], []),
        ("30;14", [30, 14]),
    ],
)
def test_reminders_as_the_office_writes_them(given, days):
    assert reminder_days(given) == days


@pytest.mark.parametrize(
    "given", ["14, a", "91", "-1", "1.5", [True], [1.0], "1,2,3,4,5,6,7,8,9", {"days": 14}, "١٤"]
)
def test_reminders_that_are_refused(given):
    with pytest.raises(DomainError) as refused:
        reminder_days(given)
    assert refused.value.code == "invalid_reminders"


@pytest.mark.parametrize(
    "now,category,words",
    [
        (
            athens("2026-10-30"),
            "vat",
            "Σε 14 ημέρες λήγει μια πληρωμή σας. Το ποσό και ο κωδικός πληρωμής είναι στον χώρο σας.",
        ),
        (athens("2026-11-11"), "", "Σε 2 ημέρες λήγει μια προθεσμία σας. Δείτε τι χρειάζεται."),
        (athens("2026-11-12"), "", "Αύριο λήγει μια προθεσμία σας. Δείτε τι χρειάζεται."),
        (athens("2026-11-13"), "", "Σήμερα λήγει μια προθεσμία σας. Δείτε τι χρειάζεται."),
    ],
)
def test_a_reminder_says_how_far_the_deadline_is_and_nothing_of_the_office(now, category, words):
    item = SimpleNamespace(due_at=athens("2026-11-13", 23, 59), category=category)
    assert reminder_notice(item, now)[1] == words


def test_the_sweep_sends_each_reminder_once_and_nothing_on_the_day_or_after(cast, monkeypatch):
    """Swept every three hours for five weeks, as the scheduler would: three reminders after the notice, each once."""
    at(monkeypatch, athens("2026-10-26", 10))
    item = added(cast, "2026-11-13")
    moment, sent = athens("2026-10-26", 10), []
    while moment < athens("2026-11-30"):
        at(monkeypatch, moment)
        if sweep(cast):
            sent.append(moment)
        moment += timedelta(hours=3)
    assert sent == [athens("2026-10-30", 10), athens("2026-11-06", 10), athens("2026-11-11", 10)]
    assert keys(cast, item) == {
        f"obligation-created:{item.id}",
        f"obligation:{item.id}:r1:d14",
        f"obligation:{item.id}:r1:d7",
        f"obligation:{item.id}:r1:d2",
    }
    with tenant_context(cast.A.id):
        item.refresh_from_db()
        said = Notification.objects.get(
            event_key=f"obligation:{item.id}:r1:d7", recipient=cast.owner_a, channel="inapp"
        ).action_text
    assert (
        item.next_reminder_at is None and said == "Σε 7 ημέρες λήγει μια προθεσμία σας. Δείτε τι χρειάζεται."
    )
    assert keys(cast, item, "helper") == set()  # no tasks right, no deadlines


def test_a_reminder_late_from_an_earlier_day_never_becomes_one_on_the_day_itself(cast, monkeypatch):
    """The server down on the day of the two-day reminder sent it on the deadline's own day, which the office had
    not chosen. Late on an earlier day it still goes; on the day itself only when the office chose 0."""
    at(monkeypatch, athens("2026-11-02", 10))
    late, chosen = added(cast, "2026-11-13", reminders="7, 2"), added(cast, "2026-11-13", reminders="7, 0")
    at(monkeypatch, athens("2026-11-08", 10))  # the 6th's reminders, two days late: they still go
    assert sweep(cast) == 2
    assert f"obligation:{late.id}:r1:d5" in keys(cast, late)
    at(
        monkeypatch, athens("2026-11-13", 10)
    )  # the 11th's reminder, late on the day itself: only where 0 was chosen
    assert sweep(cast) == 1
    assert f"obligation:{chosen.id}:r1:d0" in keys(cast, chosen) and not any(
        k.endswith(":d0") for k in keys(cast, late)
    )


def test_a_notice_that_waited_past_the_deadline_is_not_sent(cast, monkeypatch):
    """A reminder held for quiet hours or a provider outage went out after the deadline. After it, the office is
    told instead. The deadline's first notice too."""
    from apps.notifications.services import should_cancel

    at(monkeypatch, athens("2026-11-10", 10))
    item = added(cast, "2026-11-13", reminders="1")
    at(monkeypatch, athens("2026-11-12", 10))
    assert sweep(cast) == 1
    with tenant_context(cast.A.id):
        waiting = list(Notification.objects.filter(obligation=item, recipient=cast.owner_a))
        reminder = [n for n in waiting if n.event_key == f"obligation:{item.id}:r1:d1"]
        notice = [n for n in waiting if n.event_key == f"obligation-created:{item.id}"]
        assert reminder and notice and not any(should_cancel(n) for n in waiting)
        at(monkeypatch, athens("2026-11-14", 10))
        assert all(should_cancel(n) for n in reminder + notice)


def test_a_reminder_held_into_a_later_day_is_not_sent_with_its_old_words(cast, monkeypatch):
    """A reminder's words count the days from the day it was made. One held by quiet hours or a provider
    outage into the next day said two days for one, or «Αύριο» on the deadline's own day, which the office had not
    chosen. It is not sent; the next reminder follows."""
    from apps.notifications.services import should_cancel

    at(monkeypatch, athens("2026-11-10", 10))
    item = added(cast, "2026-11-13", reminders="2, 1")

    def held(stage, made, then):
        at(monkeypatch, made)
        assert sweep(cast) == 1
        with tenant_context(cast.A.id):
            waiting = [
                n
                for n in Notification.objects.filter(obligation=item, recipient=cast.owner_a)
                if n.event_key == f"obligation:{item.id}:r1:{stage}"
            ]
            at(monkeypatch, athens(made.date().isoformat(), 23))
            assert waiting and not any(
                should_cancel(n) for n in waiting
            )  # the same day, its words still true
            at(monkeypatch, then)
            return all(should_cancel(n) for n in waiting)

    assert held("d2", athens("2026-11-11", 10), athens("2026-11-12", 8))
    assert held("d1", athens("2026-11-12", 10), athens("2026-11-13", 10))


FCM = "https://fcm.googleapis.com/fcm/send/synthetic-subscription"


def pushes(settings, monkeypatch):
    """The push service, standing in under the app's own adapter: what each push asked of it."""
    from apps.notifications import webpush

    settings.WEBPUSH_PRIVATE_KEY = "synthetic-not-a-key"
    asked = []
    monkeypatch.setattr(
        webpush, "push", lambda **kw: asked.append(kw) or SimpleNamespace(status_code=201, headers={})
    )
    return asked


def test_a_deadlines_push_goes_no_later_than_its_words_are_true(cast, settings, monkeypatch):
    """A push the service kept a day for a phone that was off reached it after the deadline, or a reminder
    after its day («Αύριο λήγει» on the deadline's own day). The notice of a new deadline is true until the deadline,
    a reminder until its day ends in Athens; each push says so, and any other notice is kept the whole day."""
    from apps.notifications.services import should_cancel, valid_until
    from tests.support.outbox import deliver

    asked = pushes(settings, monkeypatch)
    subscribed = post(
        cast,
        "owner_a",
        "channels/push/",
        {
            "kind": "webpush",
            "address": {"endpoint": FCM, "keys": {"auth": "synthetic-auth", "p256dh": "synthetic-p256dh"}},
        },
    )
    assert subscribed.status_code == 200, subscribed.content
    at(monkeypatch, athens("2026-11-10", 10))
    item = added(cast, "2026-11-13", reminders="1")
    at(monkeypatch, athens("2026-11-12", 10))
    assert sweep(cast) == 1
    reminder_ends = athens("2026-11-13", 0)
    with tenant_context(cast.A.id):
        waiting = {
            n.event_key.rsplit(":", 1)[0] if n.channel == "webpush" else n.event_key: n
            for n in Notification.objects.filter(obligation=item, recipient=cast.owner_a)
        }
        assert valid_until(waiting[f"obligation-created:{item.id}"]) == item.due_at
        assert valid_until(waiting[f"obligation:{item.id}:r1:d1"]) == reminder_ends
        at(monkeypatch, athens("2026-11-12", 23, 59))
        assert not any(should_cancel(n) for n in waiting.values())
        at(monkeypatch, reminder_ends)  # the reminder's day is over; the deadline is not
        assert should_cancel(waiting[f"obligation:{item.id}:r1:d1"])
        assert not should_cancel(waiting[f"obligation-created:{item.id}"])
    at(monkeypatch, athens("2026-11-12", 10))
    deliver(cast, real=True)
    said = sorted(json.loads(kw["data"])["expires"] for kw in asked)
    assert said == sorted(int(when.timestamp() * 1000) for when in (item.due_at, reminder_ends))
    asked.clear()
    with tenant_context(cast.A.id):
        from apps.notifications.services import notify

        notify(cast.owner_a, "synthetic:1", "Διαβάστε.", f"/b/{cast.A.id}/", channels=["push"])
    deliver(cast, real=True)
    [other] = asked
    assert other["ttl"] == 86400 and "expires" not in json.loads(other["data"])


def test_a_push_is_kept_by_the_service_no_longer_than_it_is_true(settings, monkeypatch):
    """A day at most, as before; less when the notice stops being true sooner, and never under a minute (a
    push service refuses a time-to-live of 0 as «drop it now»)."""
    from datetime import timezone as dt_timezone
    from apps.notifications.channels import send_webpush

    asked = pushes(settings, monkeypatch)
    now = datetime.now(dt_timezone.utc)
    soon = now + timedelta(hours=3)
    for expires in (
        None,
        soon,
        now + timedelta(seconds=5),
        now - timedelta(hours=1),
        now + timedelta(days=9),
    ):
        result = send_webpush(
            {"endpoint": FCM, "keys": {}}, "Διαβάστε.", "/b/synthetic/", "synthetic-id", expires
        )
        assert result.status == "sent"
    ttls = [kw["ttl"] for kw in asked]
    assert ttls[0] == 86400 and 3 * 3600 - 60 <= ttls[1] <= 3 * 3600 and ttls[2:] == [60, 60, 86400]
    data = [json.loads(kw["data"]) for kw in asked]
    assert "expires" not in data[0] and data[1]["expires"] == int(soon.timestamp() * 1000)
    assert {item["body"] for item in data} == {"Διαβάστε."}


def test_a_reminder_within_twelve_hours_of_the_notice_is_skipped(cast, monkeypatch):
    at(monkeypatch, athens("2026-11-10", 22))
    assert added(cast, "2026-11-13").next_reminder_at is None  # not again at nine tomorrow, and nothing after
    at(monkeypatch, athens("2026-11-10", 20))
    assert added(cast, "2026-11-13").next_reminder_at == athens("2026-11-11")


def test_a_paid_deadline_is_not_reminded(cast, monkeypatch):
    at(monkeypatch, athens("2026-10-26", 10))
    item = added(cast, "2026-11-13", category="vat", amount="120,00", code=RF)
    with tenant_context(cast.A.id):
        Obligation.objects.filter(id=item.id).update(status="received")  # «Πλήρωσα»
    at(monkeypatch, athens("2026-10-30", 10))
    assert sweep(cast) == 0 and keys(cast, item) == {f"obligation-created:{item.id}"}


def test_a_deadline_that_lapses_undone_is_told_to_the_office_once_and_not_to_the_client(cast, monkeypatch):
    at(monkeypatch, athens("2026-11-10", 10))
    item = added(cast, "2026-11-13", reminders=[])
    at(monkeypatch, athens("2026-11-14", 10))
    for _ in range(2):
        with tenant_context(cast.A.id):
            lock_audit_chain()
            scan_for_alerts(timezone.now())
    assert sweep(cast) == 0 and keys(cast, item) == {f"obligation-created:{item.id}"}
    with tenant_context(cast.A.id):
        told = list(Notification.objects.filter(event_key=f"obligation:{item.id}:r1:lapsed", channel="inapp"))
        assert OfficeAlert.objects.filter(kind="obligation_overdue", subject_id=item.id).count() == 1
        assert not Notification.objects.filter(event_key__endswith=":lapsed", recipient=cast.owner_a).exists()
    # Once to each member of the office who handles the client and may open it, however often the sweep looks.
    assert sorted(n.recipient_id for n in told) == sorted([cast.admin.pk, cast.people["clerk"].pk])
    assert {n.action_text for n in told} == {LAPSED_NOTICE}
    # Answered while it waited (quiet hours): «Πλήρωσα» at 00:30 means the 08:00 notice is not sent.
    from apps.notifications.services import should_cancel

    with tenant_context(cast.A.id):
        assert not any(should_cancel(n) for n in told)
        Obligation.objects.filter(id=item.id).update(status="received")
        assert all(should_cancel(n) for n in told)


def test_the_office_sets_its_reminders_and_a_deadline_may_have_its_own(cast):
    assert (
        cast.client("clerk")
        .post("/office/settings/", {"reminders": "5"}, content_type="application/json", headers=JSON)
        .status_code
        == 403
    )
    page = cast.client("clerk").get("/office/settings/").content.decode()
    assert "14, 7, 2 ημέρες" in page and "Τις αλλάζει ο διαχειριστής γραφείου." in page
    bad = cast.client("admin").post(
        "/office/settings/", {"reminders": "100"}, content_type="application/json", headers=JSON
    )
    assert bad.status_code == 400 and bad.json()["error"] == "invalid_reminders"
    saved = cast.client("admin").post(
        "/office/settings/", {"reminders": "21, 3"}, content_type="application/json", headers=JSON
    )
    assert saved.status_code == 200 and saved.json()["reminders"] == [21, 3], saved.content
    assert Firm.objects.get(id=cast.firm.id).reminder_days == [21, 3]
    assert FirmEvent.objects.filter(firm=cast.firm, action="reminders.changed", subject="21,3").exists()
    assert 'value="21, 3"' in cast.client("admin").get("/office/send/").content.decode()
    due = (timezone.localdate() + timedelta(days=40)).isoformat()
    office = post(
        cast,
        "admin",
        "office/obligations/create/",
        {"title": "SYNTHETIC", "action_text": "SYNTHETIC", "due_date": due},
    )
    own = post(
        cast,
        "admin",
        "office/obligations/create/",
        {"title": "SYNTHETIC own", "action_text": "SYNTHETIC", "due_date": due, "reminders": "10"},
    )
    sent = compose(cast, clients=("B",), due_date=due, reminders="9, 1")
    assert office.status_code == own.status_code == sent.status_code == 201, (
        office.content,
        own.content,
        sent.content,
    )
    with tenant_context(cast.A.id):
        assert Obligation.objects.get(id=office.json()["id"]).reminder_days == [21, 3]
        assert Obligation.objects.get(id=own.json()["id"]).reminder_days == [10]
    with tenant_context(cast.B.id):
        assert Obligation.objects.get().reminder_days == [9, 1]
    assert compose(cast, clients=("B",), reminders="SYNTHETIC").json()["error"] == "invalid_reminders"
    with tenant_context(cast.B.id):
        assert Obligation.objects.count() == 1  # a wrong field sends nothing to anyone


def test_a_settings_change_without_the_reminders_field_leaves_them_as_they_are(cast):
    """A POST without the field turned every reminder off. The form always sends it: empty means none."""
    admin = cast.client("admin")
    kept = admin.post("/office/settings/", {}, content_type="application/json", headers=JSON)
    assert kept.status_code == 200 and kept.json()["reminders"] == [14, 7, 2], kept.content
    assert Firm.objects.get(id=cast.firm.id).reminder_days == [14, 7, 2]
    assert not FirmEvent.objects.filter(firm=cast.firm, action="reminders.changed").exists()
    assert (
        cast.client("clerk")
        .post("/office/settings/", {}, content_type="application/json", headers=JSON)
        .status_code
        == 403
    )
    none = admin.post("/office/settings/", {"reminders": ""}, content_type="application/json", headers=JSON)
    assert none.json()["reminders"] == [] and Firm.objects.get(id=cast.firm.id).reminder_days == []


# Where the office enters a deadline ------------


@pytest.mark.parametrize(
    "given_as",
    [
        {"due_date": "0001-01-01"},
        {"due_date": "2101-01-01"},
        {"due_at": "9999-12-31T23:59:00-12:00"},
        {"due_at": "0001-01-01T00:00:00+14:00"},
    ],
)
def test_a_deadline_in_an_impossible_year_is_refused_with_its_reason(cast, given_as):
    """The reminders' dates overflowed, and the office's form answered 500 in HTML."""
    refused = post(
        cast,
        "admin",
        "office/obligations/create/",
        {"title": "SYNTHETIC", "action_text": "SYNTHETIC", **given_as},
    )
    assert (refused.status_code, refused.json()["error"]) == (400, "invalid_due_date"), refused.content
    assert refused.json()["message"] == "Η ημερομηνία πρέπει να είναι από το 2000 έως το 2100."
    with tenant_context(cast.A.id):
        assert not Obligation.objects.exists()


def test_a_deadline_already_past_is_refused_where_the_office_enters_it_and_one_today_is_taken(
    cast, monkeypatch
):
    """A day's deadline ends at 23:59 Greek time, so today's is still taken. A service, as the tests of lateness use,
    takes a past one as given."""
    today = timezone.localdate()
    at(monkeypatch, athens(today.isoformat(), 12))
    fields = {"title": "SYNTHETIC", "action_text": "SYNTHETIC"}
    yesterday = (today - timedelta(days=1)).isoformat()
    for past in ({"due_date": yesterday}, {"due_at": athens(today.isoformat(), 11, 59).isoformat()}):
        refused = post(cast, "admin", "office/obligations/create/", {**fields, **past})
        assert (refused.status_code, refused.json()["error"]) == (400, "due_in_past"), refused.content
        assert refused.json()["message"] == "Η προθεσμία έχει ήδη περάσει. Ελέγξτε την ημερομηνία."
    sent = compose(cast, due_date=yesterday)
    assert (sent.status_code, sent.json()["error"]) == (400, "due_in_past"), sent.content
    for business in (cast.A, cast.B):
        with tenant_context(business.id):
            assert not Obligation.objects.exists()
    taken = post(cast, "admin", "office/obligations/create/", {**fields, "due_date": today.isoformat()})
    assert taken.status_code == 201, taken.content
    assert added(cast, yesterday).due_at < timezone.now()


# DEADLINES-02: reopened, the client hears at once
# ---------------------------------------------------------------------


def test_a_reopened_deadline_tells_the_client_at_once_and_is_reminded_anew(cast):
    due = (timezone.localdate() + timedelta(days=10)).isoformat()
    item = post(
        cast,
        "admin",
        "office/obligations/create/",
        {"title": "SYNTHETIC", "action_text": "SYNTHETIC", "due_date": due},
    ).json()["id"]
    assert (
        post(cast, "owner_a", f"obligations/{item}/action/", {"action": "submit", "revision": 1}).status_code
        == 200
    )
    reopened = post(
        cast,
        "admin",
        f"obligations/{item}/action/",
        {"action": "reopen", "revision": 1, "note": "SYNTHETIC page two"},
    )
    assert reopened.status_code == 200, reopened.content
    with tenant_context(cast.A.id):
        told = Notification.objects.get(
            event_key=f"obligation:{item}:r2:reopened", recipient=cast.owner_a, channel="inapp"
        )
        obligation = Obligation.objects.get(id=item)
    assert told.action_text == REOPENED_NOTICE and obligation.status == "open"
    assert obligation.next_reminder_at > timezone.now() + timedelta(hours=12)


# DEADLINES-03: one deadline or message to many clients ---------------------------------------------------------------


def test_one_deadline_reaches_each_chosen_client_as_from_their_own_page(cast):
    response = compose(cast)
    assert response.status_code == 201, response.content
    body = response.json()
    assert set(body.pop("sent_ids")) == {
        str(cast.A.id),
        str(cast.B.id),
    }  # the page unticks these (sent in groups)
    assert body == {
        "sent": 2,
        "skipped": [],
        "message": "Η προθεσμία στάλθηκε σε 2 πελάτες.",
        "redirect": "/office/send/",
    }
    for business, owner in ((cast.A, cast.owner_a), (cast.B, cast.owner_b)):
        with tenant_context(business.id):
            item = Obligation.objects.get(title="SYNTHETIC deadline")
            assert Notification.objects.filter(
                event_key=f"obligation-created:{item.id}", recipient=owner
            ).exists()
            assert (
                AuditEvent.objects.get(event="obligation.created", object_id=str(item.id)).actor_id
                == cast.admin.pk
            )
    page = cast.client("owner_b").get(cast.page(cast.B, f"obligations/{item.id}/")).content.decode()
    assert "SYNTHETIC instructions" in page


def test_one_message_reaches_each_chosen_client_conversation(cast):
    response = compose(cast, kind="message", body="SYNTHETIC news for every client")
    assert response.status_code == 201 and response.json()["sent"] == 2, response.content
    for who, business in (("owner_a", cast.A), ("owner_b", cast.B)):
        assert (
            "SYNTHETIC news for every client"
            in cast.client(who).get(cast.page(business, "messages/")).content.decode()
        )
        with tenant_context(business.id):
            told = Notification.objects.get(
                event_key__startswith="reply:", recipient=cast.people[who], channel="inapp"
            )
        assert told.action_text == COMPOSED_NOTICE


def test_a_client_it_cannot_reach_now_is_named_and_gets_nothing(cast):
    flags(cast, "B", read_only=True)
    response = compose(cast)
    assert response.status_code == 201 and response.json()["sent"] == 1
    assert [s["name"] for s in response.json()["skipped"]] == ["SYNTHETIC Beta"]
    assert "Δεν στάλθηκε σε: SYNTHETIC Beta" in response.json()["message"]
    with tenant_context(cast.B.id):
        assert not Obligation.objects.exists()
    flags(cast, "B", read_only=False)
    with tenant_context(cast.B.id):  # the admin may no longer add deadlines there
        Membership.objects.filter(person=cast.admin).update(rights=["documents"])
    response = compose(cast, clients=("B",))
    assert response.status_code == 409 and "redirect" not in response.json()
    assert response.json()["skipped"][0]["reason"] == "δεν έχετε πρόσβαση"


def test_a_device_revoked_while_the_send_waited_sends_nothing_more(cast, monkeypatch):
    """The device is read again under each client's lock, as for every other write: a revocation committed
    while the send waited for a client's lock (from the person's other device) stops it there."""
    import apps.audit.services
    from apps.accounts.models import Device

    taken = apps.audit.services.lock_audit_chain

    def waited():
        taken()
        Device.objects.filter(id=cast.devices["admin"].id).update(revoked_at=timezone.now())

    monkeypatch.setattr(apps.audit.services, "lock_audit_chain", waited)
    response = compose(cast)
    assert response.status_code == 409 and response.json()["sent"] == 0, response.content
    for business in (cast.A, cast.B):
        with tenant_context(business.id):
            assert not Obligation.objects.exists()


@pytest.mark.parametrize("kind,extra", [("deadline", {}), ("message", {"body": "SYNTHETIC message"})])
def test_a_group_sent_again_after_its_answer_was_lost_gives_nobody_a_second_copy(cast, kind, extra):
    """The page names each send, and a group sent again under that name (its answer lost on the way) is answered
    with what the first one made at each client. Without the name, or under a new one, it is a new send."""
    from apps.messaging.models import Message

    first = compose(cast, kind=kind, send_key=ONE_SEND, **extra)
    again = compose(cast, kind=kind, send_key=ONE_SEND, **extra)
    assert first.status_code == again.status_code == 201, again.content
    assert again.json()["sent_ids"] == first.json()["sent_ids"] and again.json()["sent"] == 2
    model = Obligation if kind == "deadline" else Message
    for business in (cast.A, cast.B):
        with tenant_context(business.id):
            assert model.objects.filter(**({"direction": "out"} if kind == "message" else {})).count() == 1
    assert compose(cast, kind=kind, send_key="not-a-key", **extra).json()["error"] == "invalid_key"


def test_a_group_is_refused_a_past_date_at_each_client_and_answered_after_its_date(cast, monkeypatch):
    """The date was checked once, before any client, so one that passed while the group waited was added
    as a past deadline, and a group sent again after the date, its answer lost, was refused before it was looked up."""
    today = timezone.localdate()
    at(monkeypatch, athens(today.isoformat(), 12))
    soon = {"due_date": "", "due_at": athens(today.isoformat(), 13).isoformat()}
    first = compose(cast, send_key=ONE_SEND, **soon)
    assert first.status_code == 201, first.content
    at(monkeypatch, athens(today.isoformat(), 14))
    again = compose(cast, send_key=ONE_SEND, **soon)
    assert again.status_code == 201 and again.json()["sent_ids"] == first.json()["sent_ids"], again.content
    late = compose(cast, send_key=str(uuid.uuid4()), **soon)  # a new group, its moment past
    assert late.status_code == 409 and {s["reason"] for s in late.json()["skipped"]} == {
        "Η προθεσμία έχει ήδη περάσει. Ελέγξτε την ημερομηνία."
    }
    for business in (cast.A, cast.B):
        with tenant_context(business.id):
            assert Obligation.objects.count() == 1


@pytest.mark.parametrize(
    "change,error",
    [
        ({"clients": []}, "clients_required"),
        ({"action_text": ""}, "action_text_required"),
        ({"due_date": "SYNTHETIC"}, "invalid_due_date"),
        ({"kind": "payment"}, "invalid_kind"),
        ({"kind": "message", "body": "   "}, "message_empty_or_too_long"),
    ],
)
def test_an_incomplete_form_sends_nothing_to_anyone(cast, change, error):
    fields = {
        "kind": "deadline",
        "title": "SYNTHETIC",
        "action_text": "SYNTHETIC",
        "due_date": "2030-11-13",
        "clients": [str(cast.A.id), str(cast.B.id)],
        **change,
    }
    response = cast.client("admin").post(
        "/office/send/", fields, content_type="application/json", headers=JSON
    )
    assert response.status_code == 400 and response.json()["error"] == error, response.content
    for business in (cast.A, cast.B):
        with tenant_context(business.id):
            assert not Obligation.objects.exists()


def test_the_composer_offers_only_this_persons_clients(cast):
    clerk = cast.client("clerk").get("/office/send/").content.decode()
    assert "SYNTHETIC Alpha" in clerk and "SYNTHETIC Beta" not in clerk
    assert compose(cast, "clerk", clients=()).json()["error"] == "clients_required"
    # A client chosen that is not this person's (the office's other client, another office's) is answered for in
    # general words, never left out and never named.
    for who, client in (("clerk", "B"), ("admin", "C")):
        refused = compose(cast, who, clients=(client,))
        assert refused.status_code == 409 and refused.json()["sent"] == 0 and "redirect" not in refused.json()
        [skipped] = refused.json()["skipped"]
        assert skipped["id"] == str(getattr(cast, client).id) and "SYNTHETIC" not in refused.content.decode()
        assert skipped["reason"].startswith("η πρόσβασή σας σε αυτόν άλλαξε")
    for business in (cast.B, cast.C):
        with tenant_context(business.id):
            assert not Obligation.objects.exists()


def test_a_client_whose_access_ended_after_the_page_opened_is_answered_for(cast):
    """The person's place at one of two chosen clients ended, and the answer read
    sent=1 with nobody skipped, which the page takes for a send to everyone chosen."""
    with tenant_context(cast.B.id):
        Membership.objects.filter(person=cast.admin).update(active=False)
    response = compose(cast)
    assert response.status_code == 201 and response.json()["sent"] == 1, response.content
    assert response.json()["sent_ids"] == [str(cast.A.id)]
    assert [s["id"] for s in response.json()["skipped"]] == [str(cast.B.id)]
    assert "SYNTHETIC Beta" not in response.content.decode()
    with tenant_context(cast.A.id):
        assert Obligation.objects.count() == 1
    with tenant_context(cast.B.id):
        assert not Obligation.objects.exists()


# DEADLINES-04: the office's own script adds deadlines, each once
# ------------------------------------------------------


def test_a_script_adds_a_payment_once_however_often_it_retries(cast):
    data = {"key": VAT_OCTOBER, "category": "vat", "amount": "1.234,56", "code": RF, "due_date": "2030-11-30"}
    first = api(cast, data)
    assert first.status_code == 201 and first.json()["created"] is True, first.content
    again = api(cast, data)
    assert again.status_code == 200 and again.json() == {"id": first.json()["id"], "created": False}
    with tenant_context(cast.A.id):
        item = Obligation.objects.get(external_key=VAT_OCTOBER)
        told = list(
            Notification.objects.filter(
                event_key=f"obligation-created:{item.id}", recipient=cast.owner_a, channel="inapp"
            ).values_list("action_text", flat=True)
        )
        event = AuditEvent.objects.get(event="obligation.created", object_id=str(item.id))
    assert item.category == "vat" and item.title == "ΦΠΑ" and told == [PAYMENT_NOTICE]
    assert event.actor_kind == "service" and event.metadata["credential"] == str(cast.calendar.id)


def test_a_script_cannot_add_a_deadline_already_past(cast):
    yesterday = (timezone.localdate() - timedelta(days=1)).isoformat()
    refused = api(
        cast,
        {"key": "SYNTHETIC-PAST", "title": "SYNTHETIC", "action_text": "SYNTHETIC", "due_date": yesterday},
    )
    assert (refused.status_code, refused.json()["error"]) == (400, "due_in_past"), refused.content
    with tenant_context(cast.A.id):
        assert not Obligation.objects.exists()


def test_a_script_names_each_deadline_and_sends_a_correct_one(cast):
    data = {"title": "SYNTHETIC", "action_text": "SYNTHETIC", "due_date": "2030-11-30"}
    assert api(cast, data).json()["error"] == "key_required"
    assert (
        api(cast, {**data, "key": "SYNTHETIC-1", "category": "vat", "amount": "0", "code": RF}).status_code
        == 400
    )
    with tenant_context(cast.A.id):
        assert not Obligation.objects.exists()


# DEADLINES-05: the client's notices, by kind, all read at once -------------------------------------------------------


def unread(cast, who="owner_a"):
    with tenant_context(cast.A.id):
        return Notification.objects.filter(
            recipient=cast.people[who], channel="inapp", opened_at__isnull=True
        ).count()


def test_notices_are_listed_by_kind_and_one_kind_at_a_time(cast):
    post(cast, "admin", "office/decisions/", {"title": "SYNTHETIC", "proposal": "SYNTHETIC"})
    assert compose(cast, clients=("A",)).status_code == 201
    shown = cast.client("owner_a").get(cast.page(cast.A, "notifications/"))
    assert [(key, count) for key, _label, count in shown.context["kinds"]] == [
        ("deadline", 1),
        ("decision", 1),
    ]
    page = shown.content.decode()
    assert 'href="?kind=deadline"' in page and 'href="?kind=decision"' in page
    deadlines = cast.client("owner_a").get(cast.page(cast.A, "notifications/") + "?kind=deadline").context
    assert [n.kind for n in deadlines["notifications"]] == ["deadline"] and deadlines["kind"] == "deadline"
    anything = cast.client("owner_a").get(cast.page(cast.A, "notifications/") + "?kind=SYNTHETIC").context
    assert anything["kind"] == "" and len(anything["notifications"]) == 2


def test_all_notices_are_marked_read_at_once(cast):
    post(cast, "admin", "office/decisions/", {"title": "SYNTHETIC", "proposal": "SYNTHETIC"})
    assert compose(cast, clients=("A",)).status_code == 201
    assert unread(cast) == 2 and unread(cast, "rep") == 2
    response = post(cast, "owner_a", "notifications/read-all/")
    assert (
        response.status_code == 200
        and response.json()["message"] == "Όλες οι ειδοποιήσεις σημειώθηκαν ως αναγνωσμένες."
    )
    assert unread(cast) == 0 and unread(cast, "rep") == 2  # each person's own
    assert (
        post(cast, "owner_a", "notifications/read-all/").json()["message"] == "Δεν υπήρχαν νέες ειδοποιήσεις."
    )


def test_the_pages_script_posts_each_form_to_its_own_address():
    """End-to-end journeys j02 and j06: a field or button named "action" hides form.action, so «Πλήρωσα»,
    «Οριστικοποίηση», «Έλαβα γνώση» and closing a document request posted to «[object HTMLInputElement]» and got 404.
    The test client never runs the script; this pins that it reads the form's attribute."""
    from django.conf import settings

    script = (settings.BASE_DIR / "static" / "app.js").read_text(encoding="utf-8")
    assert "form.action" not in script and script.count("fetch(actionOf(form),") == 2


def test_greek_public_holidays_move_a_reminder_off_them():
    """The holidays are computed here (the `holidays` package went); they matched it for every year
    from 1990 to 2099 when it was replaced. Orthodox Easter and the days it moves; May Day kept, and moved when it
    falls at a weekend or on Easter Monday (2027: Saturday, then Easter Monday, so Tuesday 4 May)."""
    from datetime import date
    from apps.obligations.greek_holidays import orthodox_easter, public_holidays

    assert [orthodox_easter(year) for year in (2025, 2026, 2027)] == [
        date(2025, 4, 20),
        date(2026, 4, 12),
        date(2027, 5, 2),
    ]
    days = public_holidays([2027])
    assert {
        date(2027, 3, 15),
        date(2027, 4, 30),
        date(2027, 5, 3),
        date(2027, 5, 1),
        date(2027, 5, 4),
        date(2027, 6, 21),
        date(2027, 3, 25),
        date(2027, 10, 28),
    } <= days and len(days) == 13
    assert date(2024, 5, 7) in public_holidays([2024]) and date(2024, 5, 1) not in public_holidays([2024])
