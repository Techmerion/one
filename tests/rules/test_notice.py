"""NOTICE-01..05: a notice says only fixed words, goes only where its person chose, is cancelled once its subject is
settled, waits for the morning in Athens, and push reaches only the known push services."""

import re
import uuid
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import pytest
from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone
from core.state import next_allowed
from core.tenancy import tenant_context
from apps.notifications.models import Notification
from apps.notifications.services import notify, notify_owners
from apps.updates.models import UpdateItem
from tests.support.acts import flags, post, send, set_rights
from tests.support.ceremony import JSON
from tests.support.content import Model, run_worker
from tests.support.defects import given
from tests.support.outbox import deliver, notices

ATHENS = ZoneInfo("Europe/Athens")
FCM = "https://fcm.googleapis.com/fcm/send/synthetic-subscription"


def due():
    return (timezone.now() + timedelta(days=7)).isoformat()


def subscribe(cast, who, endpoint=FCM):
    return post(
        cast,
        who,
        "channels/push/",
        {
            "kind": "webpush",
            "address": {
                "endpoint": endpoint,
                "keys": {"auth": "synthetic-auth", "p256dh": "synthetic-p256dh"},
            },
        },
    )


def everyone(cast):
    with tenant_context(cast.A.id):
        return list(Notification.objects.all())


# NOTICE-01: fixed words that name nothing --------------------------------------------------------------------------


def test_every_notice_and_email_is_fixed_wording_without_content_or_links(cast):
    question = send(cast, "owner_a", "SYNTHETIC-CONTENT question")
    send(cast, "admin", "SYNTHETIC-CONTENT reply", reply_to=question)
    asked = post(
        cast,
        "admin",
        "approvals/create/",
        {
            "approver": cast.owner_a.pk,
            "kind": "internal",
            "title": "SYNTHETIC-CONTENT approval",
            "description": "SYNTHETIC-CONTENT IBAN GR00",
        },
    ).json()["id"]
    assert (
        post(
            cast,
            "owner_a",
            f"approvals/{asked}/decide/",
            {"decision": "approved", "version": 1, "comment": "SYNTHETIC-CONTENT"},
        ).status_code
        == 200
    )
    item = post(
        cast,
        "admin",
        "office/obligations/create/",
        {
            "title": "SYNTHETIC-CONTENT filing",
            "due_at": due(),
            "action_text": "SYNTHETIC-CONTENT pay 1.234,56 EUR",
        },
    )
    assert (
        post(
            cast, "owner_a", f"obligations/{item.json()['id']}/action/", {"action": "submit", "revision": 1}
        ).status_code
        == 200
    )
    assert (
        post(
            cast,
            "admin",
            "office/decisions/",
            {"title": "SYNTHETIC-CONTENT proposal", "proposal": "SYNTHETIC-CONTENT"},
        ).status_code
        == 201
    )
    deliver(cast, real=True)
    kinds = {notice.event_key.split(":")[0] for notice in everyone(cast)}
    given(
        kinds
        >= {
            "message",
            "reply",
            "approval",
            "approval-decided",
            "obligation-created",
            "obligation",
            "decision",
        },
        f"every kind of notice was made: {kinds}",
    )
    for notice in everyone(cast):
        assert "SYNTHETIC" not in notice.action_text and "SYNTHETIC" not in notice.path, notice.event_key
    given(mail.outbox, "the email notices were handed to the mail backend")
    for email in mail.outbox:
        text = email.subject + email.body
        assert "SYNTHETIC" not in text and "http" not in text and "/b/" not in text


# NOTICE-02: only the person's own routes ------------------------------------------------------------------------


def test_push_goes_only_to_a_live_device_that_subscribed(cast):
    assert subscribe(cast, "owner_a").status_code == 200
    send(cast, "admin", "SYNTHETIC reply", reply_to=send(cast, "owner_a", "SYNTHETIC question"))
    with tenant_context(cast.A.id):
        pushed = {notice.recipient_id for notice in Notification.objects.filter(channel="webpush")}
    assert pushed == {cast.owner_a.pk}
    courier = deliver(cast)
    assert [destination["endpoint"] for channel, destination, _p in courier.sent if channel == "webpush"] == [
        FCM
    ]
    from apps.accounts.models import Device

    Device.objects.filter(id=cast.devices["owner_a"].id).update(revoked_at=timezone.now())
    send(cast, "admin", "SYNTHETIC second reply", reply_to=send(cast, "rep", "SYNTHETIC question"))
    with tenant_context(cast.A.id):
        assert Notification.objects.filter(channel="webpush").count() == 1


@pytest.mark.parametrize("stored", [["sms", "viber", "inapp"], ["webpush", "inapp"]])
def test_a_route_the_app_no_longer_has_is_never_used(cast, stored):
    flags(cast, channels=stored)  # push as a business route skipped the checks on the person's own devices
    send(cast, "admin", "SYNTHETIC reply", reply_to=send(cast, "owner_a", "SYNTHETIC question"))
    with tenant_context(cast.A.id):
        assert set(Notification.objects.filter(recipient=cast.owner_a).values_list("channel", flat=True)) == {
            "inapp"
        }


@pytest.mark.parametrize("channels", ["webpush", "push", "", "inapp,sms"])
def test_a_business_chooses_only_between_the_app_and_email(cast, channels):
    refused = post(cast, "admin", "office/admin/security/", {"channels": channels})
    assert refused.status_code == 400 and refused.json()["error"] == "invalid_channels"
    assert post(cast, "admin", "office/admin/security/", {"channels": "inapp, email"}).status_code == 200


@pytest.mark.parametrize("kads,reaches", [("69", True), ("69.20", True), ("47.29", False)])
def test_an_update_reaches_a_client_whose_kad_codes_it_names(cast, monkeypatch, kads, reaches):
    created = post(
        cast,
        "admin",
        "office/updates/",
        {"kind": "news", "title": "SYNTHETIC news", "body": "SYNTHETIC body", "kads": kads},
    )
    assert created.status_code == 201, created.content
    run_worker(cast.worker_token, cast.A, ["match_update"], Model(), monkeypatch)
    with tenant_context(cast.A.id):  # business A's activity is KAD 69.20
        item = UpdateItem.objects.get(id=created.json()["id"])
    assert item.status == ("published" if reaches else "not_matched")
    assert bool(notices(cast, "owner_a", "update:")) == reaches
    # Why it matters to the client may repeat the body, which is encrypted: so is it.
    assert b"synthetic" not in bytes(item.match_reason_enc)
    shown = cast.client("owner_a").get(cast.page(cast.A, "updates/")).content.decode()
    assert ("Γιατί σας αφορά: synthetic" in shown) == reaches


@pytest.mark.parametrize("kads,error", [("", "kads_required"), ("ΚΑΔ 69", "invalid_kad")])
def test_an_update_names_kad_codes_the_match_can_read(cast, kads, error):
    refused = post(
        cast,
        "admin",
        "office/updates/",
        {"kind": "news", "title": "SYNTHETIC news", "body": "SYNTHETIC body", "kads": kads},
    )
    assert refused.status_code == 400 and refused.json()["error"] == error


def test_news_opt_out_stops_news_but_never_service_notices(cast):
    assert post(cast, "owner_a", "notifications/preferences/", {"updates": False}).status_code == 200
    with tenant_context(cast.A.id):
        news = UpdateItem.objects.create(kind="news", title="SYNTHETIC news", status="published")
        notify_owners(
            f"update:{news.id}", "Διαβάστε τη νέα ενημέρωση.", f"/b/{cast.A.id}/updates/", "updates"
        )
    assert notices(cast, "owner_a", "update:") == set() and notices(cast, "rep", "update:") == {"queued"}
    assert (
        post(
            cast,
            "admin",
            "office/obligations/create/",
            {"title": "SYNTHETIC", "due_at": due(), "action_text": "SYNTHETIC"},
        ).status_code
        == 201
    )
    assert notices(cast, "owner_a", "obligation-created:") == {"queued"}
    assert post(cast, "rep", "notifications/preferences/", {"updates": False}).status_code == 200
    deliver(cast)
    assert notices(cast, "rep", "update:") == {"cancelled"}


def test_a_notice_reaches_only_those_who_may_open_its_page(cast):
    set_rights(cast, "rep", {"documents", "messages", "reports"})  # no decisions, tasks or updates
    assert (
        post(cast, "admin", "office/decisions/", {"title": "SYNTHETIC", "proposal": "SYNTHETIC"}).status_code
        == 201
    )
    assert (
        post(
            cast,
            "admin",
            "office/obligations/create/",
            {"title": "SYNTHETIC", "due_at": due(), "action_text": "SYNTHETIC"},
        ).status_code
        == 201
    )
    for kind in ("decision:", "obligation-created:"):
        assert notices(cast, "owner_a", kind) == {"queued"} and notices(cast, "rep", kind) == set(), kind


def told(cast, who):
    with tenant_context(cast.A.id):
        return set(
            Notification.objects.filter(recipient=cast.people[who]).values_list("event_key", flat=True)
        )


def decided(cast, asker, approver, kind):
    asked = post(
        cast,
        asker,
        "approvals/create/",
        {
            "approver": cast.people[approver].pk,
            "kind": kind,
            "title": "SYNTHETIC",
            "description": "SYNTHETIC",
        },
    ).json()["id"]
    assert (
        post(cast, approver, f"approvals/{asked}/decide/", {"decision": "approved", "version": 1}).status_code
        == 200
    )
    return f"approval-decided:{asked}"


def test_the_office_is_told_only_of_what_it_may_open(cast):
    """The same for the office: the clerk has no payroll, and here no tasks; an approval between the
    client's own people is theirs alone. Without the messages and approvals rights, no new message, file or answer."""
    set_rights(cast, "clerk", {"documents", "messages", "reports", "approvals"})
    payroll = f"message:{send(cast, 'owner_a', 'SYNTHETIC payroll question', required_right='payroll')}"
    plain = f"message:{send(cast, 'owner_a', 'SYNTHETIC question')}"
    item = post(
        cast,
        "admin",
        "office/obligations/create/",
        {"title": "SYNTHETIC", "due_at": due(), "action_text": "SYNTHETIC"},
    ).json()["id"]
    assert (
        post(cast, "owner_a", f"obligations/{item}/action/", {"action": "submit", "revision": 1}).status_code
        == 200
    )
    theirs, ours = (
        decided(cast, "owner_a", "rep", "internal"),
        decided(cast, "admin", "owner_a", "office_prepared"),
    )
    obligation = {key for key in told(cast, "admin") if key.startswith(f"obligation:{item}:")}
    assert obligation and told(cast, "admin") >= {payroll, plain, ours}
    assert told(cast, "clerk") & ({payroll, plain, ours, theirs} | obligation) == {plain, ours}
    assert theirs not in told(cast, "admin")
    set_rights(cast, "clerk", {"documents", "reports"})
    before = told(cast, "clerk"), told(cast, "admin")
    send(cast, "owner_a", "SYNTHETIC question")
    assert (
        cast.client("owner_a")
        .post(
            cast.page(cast.A, "documents/upload/"),
            {"file": SimpleUploadedFile("note.txt", b"SYNTHETIC note")},
            headers=JSON,
        )
        .status_code
        == 201
    )  # inbox work too
    answered = decided(cast, "admin", "owner_a", "office_prepared")
    assert len(told(cast, "admin") - before[1]) == 3 and answered in told(cast, "admin")
    assert told(cast, "clerk") == before[0]


# NOTICE-03: a settled subject cancels its waiting notice --------------------------------------------------------


@pytest.mark.parametrize("waiting", ["queued", "undelivered"])
def test_a_reopened_obligation_cancels_the_notice_of_its_old_revision(cast, waiting):
    item = post(
        cast,
        "admin",
        "office/obligations/create/",
        {"title": "SYNTHETIC", "due_at": due(), "action_text": "SYNTHETIC"},
    ).json()["id"]
    with tenant_context(cast.A.id):  # undelivered: refused for good, waiting for the office
        Notification.objects.filter(event_key__startswith="obligation-created:").update(status=waiting)
    assert (
        post(
            cast,
            "admin",
            f"obligations/{item}/action/",
            {"action": "reopen", "revision": 1, "note": "SYNTHETIC more"},
        ).status_code
        == 200
    )
    deliver(cast)
    assert notices(cast, "owner_a", "obligation-created:") == {"cancelled"}


def test_a_cancelled_payment_is_told_on_every_channel_and_its_older_notices_stop(cast):
    """A push notice's key ends with its device, so the cancellation's push was
    taken for an older notice and never sent: the app and the email told the client, the phone did not."""
    from apps.notifications.services import should_cancel

    assert subscribe(cast, "owner_a").status_code == 200
    item = post(
        cast,
        "admin",
        "office/obligations/create/",
        {"title": "SYNTHETIC", "due_at": due(), "action_text": "SYNTHETIC"},
    ).json()["id"]
    assert (
        post(
            cast,
            "admin",
            f"obligations/{item}/action/",
            {"action": "cancel", "revision": 1, "note": "SYNTHETIC"},
        ).status_code
        == 200
    )
    with tenant_context(cast.A.id):
        mine = Notification.objects.filter(recipient=cast.owner_a, obligation_id=item)
        news = list(mine.filter(event_key__contains=":cancelled"))
        assert {n.channel for n in news} == {"inapp", "email", "webpush"}
        assert not any(should_cancel(n) for n in news)
        older = list(mine.filter(event_key__startswith="obligation-created:"))
        assert {n.channel for n in older} == {"inapp", "email", "webpush"}
        assert all(should_cancel(n) for n in older)


@pytest.mark.parametrize(
    "day,hour,reminded", [("2026-10-24", 12, False), ("2026-10-28", 12, False), ("2026-10-26", 1, True)]
)
def test_decision_reminders_wait_for_a_working_day_as_the_others_do(cast, monkeypatch, day, hour, reminded):
    """Obligations and approvals were reminded on working days only, a proposal every day (a Saturday and the
    28 October holiday, then a Monday, at one in the morning when it is still Sunday in UTC)."""
    from apps.audit.services import lock_audit_chain
    from apps.obligations.services import reminders

    decision = post(
        cast, "admin", "office/decisions/", {"title": "SYNTHETIC", "proposal": "SYNTHETIC"}
    ).json()["id"]
    moment = (
        datetime.fromisoformat(day)
        .replace(hour=hour, tzinfo=ZoneInfo("Europe/Athens"))
        .astimezone(ZoneInfo("UTC"))
    )
    monkeypatch.setattr(timezone, "now", lambda: moment)  # in UTC, as the server's clock
    with tenant_context(
        cast.A.id
    ):  # the proposal's own notice shares the key on the real date; only reminders count
        Notification.objects.filter(event_key__startswith=f"decision:{decision}:").delete()
        lock_audit_chain()
        reminders()
    assert bool(notices(cast, "owner_a", f"decision:{decision}:v1:{day}")) == reminded


def test_a_confirmed_decision_cancels_its_waiting_reminders(cast):
    decision = post(
        cast, "admin", "office/decisions/", {"title": "SYNTHETIC", "proposal": "SYNTHETIC"}
    ).json()["id"]
    assert post(cast, "owner_a", f"decisions/{decision}/confirm/", {"version": 1}).status_code == 200
    deliver(cast)
    assert notices(cast, "owner_a", "decision:") == notices(cast, "rep", "decision:") == {"cancelled"}


def test_a_cancelled_notice_leaves_the_unread_count_and_still_opens(cast):
    def unread():
        return cast.client("owner_a").get(cast.page(cast.A, "notifications/")).context["unread_count"]

    decision = post(
        cast, "admin", "office/decisions/", {"title": "SYNTHETIC", "proposal": "SYNTHETIC"}
    ).json()["id"]
    waiting = unread()
    assert post(cast, "owner_a", f"decisions/{decision}/confirm/", {"version": 1}).status_code == 200
    deliver(cast)
    assert notices(cast, "owner_a", "decision:") == {"cancelled"} and unread() == waiting - 1
    with tenant_context(cast.A.id):
        item = Notification.objects.get(
            recipient=cast.owner_a, event_key__startswith="decision:", channel="inapp"
        )
    assert post(cast, "owner_a", f"notifications/{item.id}/open/").status_code == 200
    with tenant_context(cast.A.id):
        item.refresh_from_db()
    assert item.status == "cancelled" and item.opened_at  # opened, as the person did, and still cancelled


def test_the_notices_page_says_what_the_unread_count_counts(cast):
    """New, opened, or no longer needed: the list showed the courier's status, so a notice made at night read
    "queued" until the morning."""
    decision = post(
        cast, "admin", "office/decisions/", {"title": "SYNTHETIC", "proposal": "SYNTHETIC"}
    ).json()["id"]
    with tenant_context(cast.A.id):
        item = Notification.objects.get(
            recipient=cast.owner_a, event_key__startswith="decision:", channel="inapp"
        )

    def label():
        shown = cast.client("owner_a").get(cast.page(cast.A, "notifications/")).content.decode()
        return re.search(
            r'· ([^<]+)</small></div><form method="post" action="[^"]+/notifications/' + str(item.id), shown
        )[1]

    assert label() == "Νέα"
    assert post(cast, "owner_a", f"decisions/{decision}/confirm/", {"version": 1}).status_code == 200
    deliver(cast)
    assert label() == "Δεν χρειάζεται πια"
    post(cast, "owner_a", f"notifications/{item.id}/open/")
    assert label() == "Ανοίχτηκε"


def test_reaching_the_page_a_notice_points_to_reads_it(cast):
    """By any route: the dummy run left nine notices "new", and counted, after each was dealt with on its page."""
    post(cast, "admin", "office/decisions/", {"title": "SYNTHETIC", "proposal": "SYNTHETIC"})
    deliver(cast)
    with tenant_context(cast.A.id):
        item = Notification.objects.get(
            recipient=cast.owner_a, event_key__startswith="decision:", channel="inapp"
        )
    assert item.status == "delivered" and "#decision-" in item.path

    def unread(where="notifications/"):
        shown = cast.client("owner_a").get(cast.page(cast.A, where)).content.decode()
        return int(re.search(r'<span class="count">(\d+)</span>', shown)[1])

    before = unread()
    assert unread("documents/") == before  # another page reads nothing
    assert unread("business/") == before - 1
    with tenant_context(cast.A.id):
        item.refresh_from_db()
    assert item.status == "opened" and item.opened_at


def test_an_older_page_of_the_conversation_leaves_new_replies_unread(cast):
    """A page of older messages read the notices of new replies it never showed."""
    reply = send(cast, "admin", "SYNTHETIC reply", reply_to=send(cast, "owner_a", "SYNTHETIC question"))
    with tenant_context(cast.A.id):
        item = Notification.objects.get(recipient=cast.owner_a, event_key=f"reply:{reply}", channel="inapp")
    given(item.path.endswith(f"#message-{reply}"), "the notice points to the reply")
    for where, read in ((f"messages/?before={reply}", False), ("messages/", True)):
        cast.client("owner_a").get(cast.page(cast.A, where))
        with tenant_context(cast.A.id):
            item.refresh_from_db()
        assert bool(item.opened_at) == read, where


def test_the_unread_count_is_taken_after_a_page_reads_its_notices(cast, monkeypatch):
    """A notice for the same page, made while the page read its own, left the badge at -1."""
    from apps.notifications import services

    post(cast, "admin", "office/decisions/", {"title": "SYNTHETIC", "proposal": "SYNTHETIC"})
    real = services.opened

    def meanwhile(items):
        notify(cast.owner_a, "SYNTHETIC-meanwhile", "SYNTHETIC", cast.page(cast.A, "business/"))
        return real(items)

    monkeypatch.setattr(services, "opened", meanwhile)
    shown = cast.client("owner_a").get(cast.page(cast.A, "business/")).content.decode()
    assert re.search(r'<span class="count">(-?\d+)</span>', shown)[1] == "0"


def test_only_a_notice_shown_in_the_app_can_be_marked_opened(cast, smtp_lost):
    """An email's id travels in its Message-ID header: opening it as a notice would turn a send of unknown outcome
    into one the person "opened", and clear what the office must decide."""
    with tenant_context(cast.A.id):
        notify(cast.owner_a, "synthetic:1", "Διαβάστε.", f"/b/{cast.A.id}/", channels=["email"])
        emailed = Notification.objects.get(event_key="synthetic:1")
    deliver(cast, real=True)
    assert notices(cast, "owner_a", "synthetic:") == {"unknown"}
    assert post(cast, "owner_a", f"notifications/{emailed.id}/open/").status_code == 404
    with tenant_context(cast.A.id):
        emailed.refresh_from_db()
    assert emailed.status == "unknown" and not emailed.opened_at


@pytest.fixture
def smtp_lost(monkeypatch):
    from apps.notifications import channels
    from apps.notifications.channels import DeliveryResult

    monkeypatch.setattr(
        channels, "send_email", lambda *a: DeliveryResult("unknown", error_code="smtp_outcome_unknown")
    )


def test_a_notice_of_a_programme_that_closed_meanwhile_is_cancelled(cast):
    with tenant_context(cast.A.id):
        news = UpdateItem.objects.create(
            kind="funding",
            title="SYNTHETIC programme",
            status="published",
            expires_at=timezone.now() + timedelta(days=1),
        )
        notify_owners(
            f"update:{news.id}", "Διαβάστε τη νέα ενημέρωση.", f"/b/{cast.A.id}/updates/", "updates"
        )
        UpdateItem.objects.filter(id=news.id).update(expires_at=timezone.now() - timedelta(minutes=1))
        UpdateItem.objects.create(kind="news", title="SYNTHETIC standing news", status="published")
    deliver(cast)
    assert notices(cast, "owner_a", "update:") == {"cancelled"}
    shown = cast.client("owner_a").get(cast.page(cast.A, "updates/")).content.decode()
    assert (
        "SYNTHETIC programme" not in shown and "SYNTHETIC standing news" in shown
    )  # one with no deadline stays


def test_a_frozen_business_starts_no_new_send(cast):
    send(cast, "owner_a", "SYNTHETIC question")
    given(notices(cast, "admin", "message:") == {"queued"}, "the office's notices wait for the courier")
    flags(cast, read_only=True)
    courier = deliver(cast)
    assert courier.sent == [] and notices(cast, "admin", "message:") == {"queued"}


# NOTICE-04: quiet hours in Athens time ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "local,expected",
    [
        (
            datetime(2026, 10, 24, 23, 30),
            datetime(2026, 10, 25, 8, 0),
        ),  # the night summer time ends in Athens
        (datetime(2026, 3, 28, 23, 30), datetime(2026, 3, 29, 8, 0)),  # the night it starts
        (datetime(2026, 10, 20, 7, 59), datetime(2026, 10, 20, 8, 0)),
        (datetime(2026, 10, 20, 8, 0), datetime(2026, 10, 20, 8, 0)),
        (datetime(2026, 10, 20, 21, 59), datetime(2026, 10, 20, 21, 59)),
        (datetime(2026, 10, 20, 22, 0), datetime(2026, 10, 21, 8, 0)),
    ],
)
def test_quiet_hours_end_at_the_same_athens_hour_all_year(local, expected):
    now = local.replace(tzinfo=ATHENS).astimezone(ZoneInfo("UTC"))
    assert next_allowed(now, 22, 8) == expected.replace(tzinfo=ATHENS)


def test_a_notice_made_in_quiet_hours_waits_for_them_to_end(cast):
    hour = timezone.now().astimezone(ATHENS).hour
    flags(cast, quiet_start=hour, quiet_end=(hour + 2) % 24)
    send(cast, "admin", "SYNTHETIC reply", reply_to=send(cast, "owner_a", "SYNTHETIC question"))
    courier = deliver(cast)
    assert courier.sent == [] and notices(cast, "owner_a", "reply:") == {"queued"}
    with tenant_context(cast.A.id):
        waits = Notification.objects.filter(recipient=cast.owner_a).values_list("available_at", flat=True)
    assert all(when.astimezone(ATHENS).hour == (hour + 2) % 24 for when in waits)


def test_a_notice_the_courier_reaches_in_quiet_hours_waits_without_spending_an_attempt(cast):
    """Queued at 21:59, reached by a courier back at 22:01, it went out at night."""
    send(cast, "admin", "SYNTHETIC reply", reply_to=send(cast, "owner_a", "SYNTHETIC question"))
    hour = timezone.now().astimezone(ATHENS).hour
    flags(cast, quiet_start=hour, quiet_end=(hour + 2) % 24)  # quiet hours began after the notice was made
    courier = deliver(cast)
    assert courier.sent == [] and notices(cast, "owner_a", "reply:") == {"queued"}
    with tenant_context(cast.A.id):
        waiting = Notification.objects.filter(recipient=cast.owner_a, event_key__startswith="reply:")
        assert all(
            n.attempt_count == 0 and n.available_at.astimezone(ATHENS).hour == (hour + 2) % 24
            for n in waiting
        )


# NOTICE-05: push only to the push services' own hosts ------------------------------------------------------------


@pytest.mark.parametrize(
    "endpoint",
    [
        FCM,
        "https://updates.push.services.mozilla.com/wpush/v2/synthetic",
        "https://web.push.apple.com/synthetic",
        "https://api.push.apple.com/synthetic",
        "https://wns2-par02p.notify.windows.com/w/?token=synthetic",
    ],
)
def test_a_push_service_endpoint_is_accepted(cast, endpoint):
    assert subscribe(cast, "owner_a", endpoint).status_code == 200


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://fcm.googleapis.com/fcm/send/x",
        "https://fcm.googleapis.com.evil.example/x",
        "https://evil.example/fcm.googleapis.com/x",
        "https://user@fcm.googleapis.com/x",
        "https://fcm.googleapis.com:8443/x",
        "https://fcm.googleapis.com/x#fragment",
        "https://127.0.0.1/x",
        "https://localhost/x",
        "https://[::1]/x",
        "https://169.254.169.254/latest/meta-data",
        "https://10.0.0.5/x",
        "https://evilnotify.windows.com/x",
        "https://push.apple.com.evil.example/x",
        "file:///etc/passwd",
        "",
    ],
)
def test_any_other_endpoint_is_refused(cast, endpoint):
    response = subscribe(cast, "owner_a", endpoint)
    assert response.status_code == 400 and response.json()["error"] == "invalid_push_subscription"


def test_a_stored_endpoint_off_the_list_is_never_contacted(cast, settings, monkeypatch):
    import json
    from apps.notifications import webpush
    from core.runtime import encrypt_text
    from apps.accounts.models import ChannelBinding

    settings.WEBPUSH_PRIVATE_KEY = "synthetic-not-a-key"
    contacted = []
    monkeypatch.setattr(webpush, "push", lambda **kwargs: contacted.append(kwargs))
    binding = ChannelBinding(
        person=cast.owner_a,
        business_id=cast.A.id,
        channel="webpush",
        address_hash=uuid.uuid4().hex,
        device=cast.devices["owner_a"],
    )
    binding.address_enc = encrypt_text(
        json.dumps({"endpoint": "https://169.254.169.254/latest", "keys": {}}),
        "channel",
        cast.A.id,
        binding.id,
    )
    binding.save()
    with tenant_context(cast.A.id):
        notify(cast.owner_a, "synthetic:1", "Διαβάστε.", f"/b/{cast.A.id}/", channels=["push"])
    deliver(cast, real=True)
    assert contacted == [] and notices(cast, "owner_a", "synthetic:") == {"blocked"}


def test_a_reply_notice_reaches_its_message_past_the_newest_page(cast):
    """Past the newest 60 messages, the notice's message was nowhere on the page it led to."""
    reply = send(cast, "admin", "SYNTHETIC early reply", reply_to=send(cast, "owner_a", "SYNTHETIC question"))
    for number in range(61):
        send(cast, "owner_a", f"SYNTHETIC later {number}")
    with tenant_context(cast.A.id):
        item = Notification.objects.get(recipient=cast.owner_a, event_key=f"reply:{reply}", channel="inapp")
    assert (
        f"message-{reply}" not in cast.client("owner_a").get(cast.page(cast.A, "messages/")).content.decode()
    )
    shown = cast.client("owner_a").get(item.path.split("#")[0]).content.decode()
    assert f'id="message-{reply}"' in shown and "Πίσω στα πρόσφατα" in shown
    with tenant_context(cast.A.id):
        item.refresh_from_db()
    assert item.opened_at  # the page that shows it reads it
    # A notice made before `?at=` kept only the fragment; followed, it gets it.
    legacy = item.path.replace(f"?at={reply}", "")
    with tenant_context(cast.A.id):
        Notification.objects.filter(id=item.id).update(path=legacy)
    followed = post(cast, "owner_a", f"notifications/{item.id}/open/").json()["path"]
    assert followed == item.path and followed.startswith(legacy.split("#")[0] + f"?at={reply}")


def test_an_email_whose_time_passed_while_connecting_is_not_sent(settings, monkeypatch):
    """A deadline's reminder started at 12:59:55, connected at 13:00:05 and was sent after the deadline."""
    from apps.notifications import channels

    settings.EMAIL_BACKEND = "django.core.mail.backends.smtp.EmailBackend"
    sent = []

    class Connection:
        def open(self):
            return True

        def close(self):
            sent.append("closed")

        def send_messages(self, messages):
            sent.append("sent")
            return len(messages)

    monkeypatch.setattr(channels, "get_connection", lambda **kw: Connection())
    late = channels.send_mail(
        "synthetic-recipient@techmerion.gr",
        "SYNTHETIC",
        "SYNTHETIC",
        "key-1",
        timezone.now() - timedelta(seconds=5),
    )
    assert (late.status, late.error_code, sent) == ("blocked", "expired_before_send", ["closed"])

    def lost(self):  # A close that fails says nothing about a message that never left
        raise OSError("SYNTHETIC")

    monkeypatch.setattr(Connection, "close", lost)
    gone = channels.send_mail(
        "synthetic-recipient@techmerion.gr",
        "SYNTHETIC",
        "SYNTHETIC",
        "key-3",
        timezone.now() - timedelta(seconds=5),
    )
    assert (gone.status, gone.error_code) == ("blocked", "expired_before_send")
    monkeypatch.undo()
    settings.EMAIL_BACKEND = "django.core.mail.backends.smtp.EmailBackend"
    monkeypatch.setattr(channels, "get_connection", lambda **kw: Connection())
    on_time = channels.send_mail(
        "synthetic-recipient@techmerion.gr",
        "SYNTHETIC",
        "SYNTHETIC",
        "key-2",
        timezone.now() + timedelta(minutes=5),
    )
    assert on_time.status == "sent" and "sent" in sent


def test_push_enabled_again_after_a_new_device_in_the_same_browser(cast):
    """The browser keeps its subscription; the binding its locked device left was refused for the new one."""
    from apps.accounts.models import ChannelBinding, Device
    from tests.support.ceremony import Browser, device_link

    given(subscribe(cast, "owner_a").status_code == 200, "push on, on the first device")
    with tenant_context(cast.A.id):
        binding = ChannelBinding.objects.get(person=cast.owner_a)
    invitation_id, token = device_link(cast, "owner_a", replace=True)
    browser = Browser()
    given(browser.activate(invitation_id, token)[0].status_code == 200, "a new device, the old one locked")
    again = browser.post(
        cast.page(cast.A, "channels/push/"),
        {
            "kind": "webpush",
            "address": {"endpoint": FCM, "keys": {"auth": "synthetic-auth", "p256dh": "synthetic-p256dh"}},
        },
    )
    assert again.status_code == 200, again.content
    binding = ChannelBinding.objects.get(id=binding.id)
    assert (
        binding.revoked_at is None
        and binding.device_id == Device.objects.get(person=cast.owner_a, revoked_at__isnull=True).id
    )
    assert subscribe(cast, "rep").status_code == 409  # someone else's stays refused


def test_a_push_is_encrypted_to_the_browser_and_signed_for_its_service_only():
    """Web Push is our own code (pywebpush and ten packages it brought went): the payload as RFC 8291
    Appendix A encrypts it, a VAPID token for the push service's origin that our public key verifies, and no redirect
    followed (an endpoint is checked before it is used, not where it points)."""
    import inspect
    import json
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
    from apps.notifications import webpush as w

    sender = ec.derive_private_key(
        int.from_bytes(w.unb64url("yfWPiYE-n46HLnH0KqZOF1fJJU3MYrct3AELtAQ-oRw"), "big"), ec.SECP256R1()
    )
    body = w.encrypt(
        b"When I grow up, I want to be a watermelon",
        "BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4",
        "BTBZMqHH6r4Tts7J_aSIgg",
        sender=sender,
        salt=w.unb64url("DGv6ra1nlYgDCS1FRnbzlw"),
    )
    assert w.b64url(body) == (
        "DGv6ra1nlYgDCS1FRnbzlwAAEABBBP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27mlmlMoZIIgDll6e3vCYLocInmYW"
        "AmS6TlzAC8wEqKK6PBru3jl7A_yl95bQpu6cVPTpK4Mqgkf1CXztLVBSt2Ks3oZwbuwXPXLWyouBWLVWGNWQexSg"
        "Sxsj_Qulcy4a-fN"
    )
    key = ec.generate_private_key(ec.SECP256R1())
    header = w.vapid_header(
        "https://fcm.googleapis.com/fcm/send/synthetic", key, "mailto:office@synthetic.test", now=1000
    )
    token, public = header.removeprefix("vapid t=").split(", k=")
    signed, signature = token.rsplit(".", 1)
    raw = w.unb64url(signature)
    ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), w.unb64url(public)).verify(
        encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big")),
        signed.encode(),
        ec.ECDSA(hashes.SHA256()),
    )
    assert json.loads(w.unb64url(signed.split(".")[1])) == {
        "aud": "https://fcm.googleapis.com",
        "exp": 1000 + 43200,
        "sub": "mailto:office@synthetic.test",
    }
    assert "follow_redirects=False" in inspect.getsource(w.push)


def test_what_the_sweep_asks_about_notices_on_every_pass_has_its_indexes(cast):
    """Notices are kept, and the sweep asks every client on every pass which wait and which are out with a courier
    (waiting_to_send, mark_ambiguous_sends). Each question has an index over only those few."""
    from django.db import connection

    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT indexname, indexdef FROM pg_indexes WHERE tablename = 'notifications_notification'"
        )
        found = dict(cursor.fetchall())
    waiting, leased = found["notifications_waiting"], found["notifications_leased"]
    assert "(business_id, available_at)" in waiting and "queued" in waiting and "failed" in waiting
    assert "(business_id, lease_until)" in leased and "lease_hash" in leased


def test_hot_queries_have_their_targeted_indexes(cast):
    """Check both the index definitions and PostgreSQL's plans for the SQL the application actually issues."""
    import json
    from contextlib import contextmanager
    from types import SimpleNamespace
    from django.db import connection, transaction
    from apps.ai_jobs.services import claim
    from apps.documents.services import visible_documents
    from core.office import client_rows, waiting_links
    from core.views import context

    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT tablename, indexname, indexdef FROM pg_indexes "
            "WHERE tablename IN ('accounts_invitation', 'ai_jobs_aijob', "
            "'notifications_notification', 'documents_document')"
        )
        found = {(table, name): definition for table, name, definition in cursor.fetchall()}

    inv = found[("accounts_invitation", "accounts_inv_business_created")]
    assert "(business_id, created_at DESC)" in inv
    queued = found[("ai_jobs_aijob", "ai_jobs_queued")]
    assert "(business_id, created_at)" in queued and "queued" in queued
    leased = found[("ai_jobs_aijob", "ai_jobs_leased")]
    assert "(business_id, lease_until)" in leased and "leased" in leased
    unread = found[("notifications_notification", "notifications_unread_inapp")]
    assert "(recipient_id, business_id)" in unread and "inapp" in unread and "opened_at IS NULL" in unread
    assert "cancelled" in unread
    listed = found[("documents_document", "documents_listed_created")]
    assert "(business_id, created_at DESC, id DESC)" in listed and "WHERE (NOT withdrawn)" in listed

    def indexes(node):
        if "Index Name" in node:
            yield node["Index Name"]
        for child in node.get("Plans", []):
            yield from indexes(child)

    @contextmanager
    def query_plans():
        plans = []

        def explain(execute, sql, params, many, context):
            # Keep the original parameters and the tenant or identity scope in effect at query time.
            if sql.startswith("SELECT") and " FROM " in sql:
                execute("EXPLAIN (FORMAT JSON) " + sql, params, many, context)
                result = context["cursor"].fetchone()[0]
                if isinstance(result, str):
                    result = json.loads(result)
                plans.append((sql, params, result[0]["Plan"]))
            return execute(sql, params, many, context)

        with connection.execute_wrapper(explain):
            yield plans

    @contextmanager
    def uses(*expected):
        with query_plans() as plans:
            yield
        assert set(expected) <= {name for _, _, plan in plans for name in indexes(plan)}, plans

    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("SET LOCAL enable_seqscan = off")
        # Prevent tiny/empty-table 1-row tie-breaks from picking a 1-column FK index + Sort over ordered indexes.
        cursor.execute("SET LOCAL enable_sort = off")
        with tenant_context(cast.A.id):
            with uses("accounts_inv_business_created"):
                waiting_links(cast.A.id, set(), office=True)
            with uses("ai_jobs_queued", "ai_jobs_leased"):
                claim(cast.worker, ["publication_check"])
            member = cast.members["admin", "A"]
            with uses("documents_listed_created"):
                visible_documents(cast.admin, member)
            with query_plans() as plans:
                request = SimpleNamespace(user=cast.admin, membership=member, method="GET", path="/")
                context(request, cast.A.id, "today")
            counts = [
                (sql, params, plan)
                for sql, params, plan in plans
                if sql.startswith("SELECT COUNT(*)") and 'FROM "notifications_notification"' in sql
            ]
            assert len(counts) == 1, plans
            sql, params, plan = counts[0]
            assert sql.partition(" WHERE ")[2] == (
                '("notifications_notification"."business_id" = %s '
                'AND "notifications_notification"."channel" = %s '
                'AND "notifications_notification"."opened_at" IS NULL '
                'AND "notifications_notification"."recipient_id" = %s '
                'AND NOT ("notifications_notification"."status" = %s))'
            )
            assert params == (cast.A.id, "inapp", cast.admin.id, "cancelled")
            # On a tiny table a dirty visibility map can favor business_id until autovacuum runs.
            assert set(indexes(plan)) & {
                "notifications_unread_inapp",
                "notifications_notification_business_id_7881881c",
            }, plan
        # The office overview counts by recipient across businesses, outside the tenant transaction.
        with uses("notifications_unread_inapp"):
            client_rows(cast.admin, [], None)
