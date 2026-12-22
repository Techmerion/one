"""OFFICE-01..08: the office's own pages and the invitation email. The office starts on its own
page, has one page per client, sends every activation link by email with the steps to install and activate, sends a
new link for one that lapsed, gives deadlines as a day, offers the Windows app once its file is configured, and sends
a report from a form that asks no JSON. OFFICE-09..12: one row per notice on «Αποστολές», alerts grouped with what to
do, the management page's switches and rules, and approvals, decisions and updates added from the client's page."""

import hashlib
import re
import uuid
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import pytest
from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.template import engines
from django.utils import timezone
from apps.accounts.models import Invitation
from apps.ai_jobs.models import AutoAnswerTopic, KnowledgeItem
from apps.approvals.models import Approval
from apps.audit.models import AuditEvent
from apps.audit.services import lock_audit_chain
from apps.businesses.models import BusinessSettings, FirmStaff, Membership
from apps.businesses.services import raise_alert
from apps.notifications.models import Notification
from apps.obligations.models import Obligation
from apps.publishing.models import Submission
from apps.updates.models import UpdateItem
from core.tenancy import tenant_context
from tests.support import world
from tests.support.acts import post, send, task_form
from tests.support.defects import given
from tests.support.ceremony import Browser, JSON, link_parts


def invite(cast, by="owner_a", email=None, role="helper"):
    response = cast.client(by).post(
        cast.page(cast.A, "people/invite/"),
        {"email": email or world.unique_email("invitee"), "role": role, "rights": "documents,messages"},
        headers=JSON,
    )
    assert response.status_code == 201, response.content
    return response.json()


def emailed(address):
    """The one email sent to this address, and the link in it."""
    sent = [message for message in mail.outbox if message.to == [address]]
    assert len(sent) == 1, [message.to for message in mail.outbox]
    found = re.search(r"https?://\S+/activate/\S+", sent[0].body)
    assert found, sent[0].body
    return sent[0], found.group(0)


# OFFICE-01: the office starts on its own page ----------------------------------------------------------------------


def test_the_office_starts_on_its_own_page_and_a_client_on_theirs(cast):
    for label in ("admin", "clerk"):
        response = cast.client(label).get("/")
        assert response.status_code == 302 and response.url == "/office/", label
    response = cast.client("owner_a").get("/")
    assert response.status_code == 302 and response.url == f"/b/{cast.A.id}/"


def test_the_client_list_links_each_client_this_person_handles_to_its_page(cast):
    admin = cast.client("admin").get("/office/").content.decode()
    assert f'href="/b/{cast.A.id}/office/"' in admin and f'href="/b/{cast.B.id}/office/"' in admin
    clerk = cast.client("clerk").get("/office/").content.decode()
    assert f'href="/b/{cast.A.id}/office/"' in clerk and str(cast.B.id) not in clerk
    assert str(cast.C.id) not in admin


# OFFICE-02: one page per client, for the office only ---------------------------------------------------------------


def test_the_office_page_of_a_client_opens_for_the_office_only(cast):
    admin = cast.client("admin")
    page = admin.get(cast.page(cast.A, "office/"))
    assert page.status_code == 200 and cast.A.name in page.content.decode()
    # Each part on its own page of the client's menu.
    dates = admin.get(cast.page(cast.A, "office/dates/")).content.decode()
    assert f'action="/b/{cast.A.id}/office/obligations/create/"' in dates
    access = admin.get(cast.page(cast.A, "office/access/")).content.decode()
    assert "από 2 συσκευές" in access  # each of the client's people against the limit
    for part in ("", "numbers/", "dates/", "asked/", "approvals/", "news/", "access/"):
        assert admin.get(cast.page(cast.A, "office/" + part)).status_code == 200, part
        assert f'href="/b/{cast.A.id}/office/{part}"' in page.content.decode(), part  # in the menu
        assert cast.client("owner_a").get(cast.page(cast.A, "office/" + part)).status_code in (403, 404), part
    assert cast.client("admin").get(cast.page(cast.C, "office/")).status_code == 404


def test_an_administrator_takes_a_client_from_a_member_of_staff_on_the_clients_page(cast):
    """OFFICE_API.md told the administrator to take a client from someone, the assistant included, on the
    client's page, which had no such place. «Πρόσβαση γραφείου» there lists the office's people with their rights
    here, for the administrator only; «Αφαίρεση» and «Αποθήκευση» return to it."""
    clerk = str(FirmStaff.objects.get(person=cast.clerk).id)
    admin = cast.client("admin")
    shown = admin.get(cast.page(cast.A, "office/access/")).content.decode()
    assert 'id="staff-access"' in shown and "Πρόσβαση γραφείου" in shown and cast.clerk.email in shown
    assert (
        'id="staff-access"'
        not in cast.client("clerk").get(cast.page(cast.A, "office/access/")).content.decode()
    )
    here = {"staff_id": clerk, "business_id": str(cast.A.id)}
    nothing = admin.post("/office/assignments/", here, headers=JSON)  # no box ticked
    assert (nothing.status_code, nothing.json()["error"]) == (400, "rights_required")
    removed = admin.post("/office/assignments/", {**here, "revoke": "true"}, headers=JSON)
    assert removed.status_code == 200, removed.content
    assert (removed.json()["redirect"], removed.json()["message"]) == (
        f"/b/{cast.A.id}/office/access/#staff-access",
        "Η πρόσβαση αφαιρέθηκε.",
    )
    assert cast.client("clerk").get(cast.page(cast.A, "office/")).status_code in (401, 403, 404)
    assert (
        "Χωρίς πρόσβαση σε αυτόν τον πελάτη"
        in admin.get(cast.page(cast.A, "office/access/")).content.decode()
    )
    back = admin.post("/office/assignments/", {**here, "rights": ["documents", "messages"]}, headers=JSON)
    assert back.status_code == 201, back.content
    assert (back.json()["redirect"], back.json()["message"]) == (
        f"/b/{cast.A.id}/office/access/#staff-access",
        "Αποθηκεύτηκε.",
    )
    assert cast.client("clerk").get(cast.page(cast.A, "office/inbox/")).status_code == 200


def test_the_office_sees_a_band_on_the_clients_own_pages(cast):
    band = "Βλέπετε ό,τι βλέπει ο πελάτης"
    assert band in cast.client("admin").get(cast.page(cast.A)).content.decode()
    assert band not in cast.client("owner_a").get(cast.page(cast.A)).content.decode()


def test_the_people_page_shows_each_persons_devices_against_the_limit(cast):
    html = cast.client("owner_a").get(cast.page(cast.A, "people/")).content.decode()
    assert "Έως 2 συσκευές ανά άτομο" in html and "1 από 2 συσκευές" in html


# OFFICE-03: the invitation email ------------------------------------------------------------------------------------


def test_a_new_client_gets_the_email_with_the_link_and_the_steps_and_activates_from_it(cast):
    address = world.unique_email("new-owner")
    response = cast.client("admin").post(
        "/office/clients/",
        {"name": "SYNTHETIC Delta", "afm": "094000077", "owner_email": address},
        headers=JSON,
    )
    assert response.status_code == 201, response.content
    body = response.json()
    # The test mail backend is never claimed as a sent email; the office is told to hand the link over.
    assert body["email"]["status"] == "local" and body["open"] == f"/b/{body['business_id']}/office/"
    message, url = emailed(address)
    assert url == body["activation_url"]
    assert "SYNTHETIC Delta" in message.subject and "δύο συσκευές" in message.body
    assert "Σε κινητό" in message.body and "Σε υπολογιστή" in message.body and "Σε Mac" in message.body
    assert "Προσθήκη στο Dock" in message.body
    invitation = Invitation.objects.get(id=body["invitation_id"])
    assert invitation.email_status == "local" and invitation.emailed_at
    with tenant_context(body["business_id"]):
        event = AuditEvent.objects.get(event="invitation.emailed", object_id=str(invitation.id))
    assert event.metadata["status"] == "local" and url not in str(event.metadata)  # the link is never audited
    assert Browser().activate(*link_parts(url))[0].status_code == 200


def test_every_way_of_issuing_a_link_sends_it_by_email(cast):
    address = world.unique_email("helper2")
    body = invite(cast, email=address)
    assert emailed(address)[1] == body["activation_url"] and body["email"]["status"] == "local"
    device = cast.client("admin").post(
        cast.page(cast.A, "people/extra-device/"), {"person_id": cast.rep.pk}, headers=JSON
    )
    assert device.status_code == 201, device.content
    assert emailed(cast.rep.email)[1] == device.json()["activation_url"]
    staff_address = world.unique_email("staff")
    staff = cast.client("admin").post("/office/staff/", {"email": staff_address}, headers=JSON)
    assert staff.status_code == 201, staff.content
    message, url = emailed(staff_address)
    assert url == staff.json()["activation_url"] and "το γραφείο" in message.subject


def test_a_client_asking_for_a_device_gets_no_link_by_email(cast):
    response = cast.client("owner_a").post(cast.page(cast.A, "people/extra-device/"), {}, headers=JSON)
    assert response.status_code == 202 and not any("/activate/" in message.body for message in mail.outbox)


# OFFICE-04: a new link for one that lapsed --------------------------------------------------------------------------


def test_a_lapsed_invitation_is_sent_again_and_the_old_link_stops(cast):
    address = world.unique_email("late")
    old = invite(cast, email=address)
    Invitation.objects.filter(id=old["invitation_id"]).update(
        expires_at=timezone.now() - timedelta(minutes=1)
    )
    mail.outbox.clear()
    response = cast.client("owner_a").post(
        cast.page(cast.A, f"people/invitations/{old['invitation_id']}/renew/"), {}, headers=JSON
    )
    assert response.status_code == 201, response.content
    renewed = response.json()
    assert (
        renewed["invitation_id"] != old["invitation_id"] and emailed(address)[1] == renewed["activation_url"]
    )
    assert Invitation.objects.get(id=old["invitation_id"]).revoked_at
    assert Browser().start(*link_parts(old["activation_url"])).status_code != 200
    assert Browser().activate(*link_parts(renewed["activation_url"]))[0].status_code == 200


def test_a_link_still_valid_is_replaced_and_stops_at_once(cast):
    old = invite(cast)
    response = cast.client("admin").post(
        cast.page(cast.A, f"people/invitations/{old['invitation_id']}/renew/"), {}, headers=JSON
    )
    assert response.status_code == 201, response.content
    assert Browser().start(*link_parts(old["activation_url"])).status_code != 200


def test_a_new_link_is_refused_for_a_member_an_office_link_and_a_clerk(cast):
    with tenant_context(cast.A.id):
        spent = (
            Invitation.objects.filter(business_id=cast.A.id, person=cast.helper)
            .values_list("id", flat=True)
            .first()
        )
    assert spent

    def renew(who, item):
        return cast.client(who).post(cast.page(cast.A, f"people/invitations/{item}/renew/"), {}, headers=JSON)

    assert (
        renew("owner_a", spent).status_code == 404
    )  # already a member: a device link is the office's to issue
    staff = (
        cast.client("admin")
        .post("/office/staff/", {"email": world.unique_email("staff")}, headers=JSON)
        .json()
    )
    person_id = FirmStaff.objects.get(id=staff["staff_id"]).person_id
    office_link, where = Invitation.objects.filter(person_id=person_id).values_list("id", "business_id").get()
    response = cast.client("admin").post(
        f"/b/{where}/people/invitations/{office_link}/renew/", {}, headers=JSON
    )
    assert response.status_code == 404  # a member of staff's link is the office's own, from Προσωπικό
    lapsed = invite(cast)
    assert renew("clerk", lapsed["invitation_id"]).status_code in (403, 404)
    assert renew("owner_b", lapsed["invitation_id"]).status_code == 404


# OFFICE-05: deadlines as a day -------------------------------------------------------------------------------------


def test_a_deadline_given_as_a_day_ends_that_day_in_greek_time(cast):
    response = cast.client("admin").post(
        cast.page(cast.A, "office/obligations/create/"),
        {
            "title": "SYNTHETIC filing",
            "action_text": "SYNTHETIC upload the invoices",
            "due_date": "2030-11-30",
        },
        headers=JSON,
    )  # in the future: a past one is refused
    assert response.status_code == 201, response.content
    with tenant_context(cast.A.id):
        due = Obligation.objects.get(id=response.json()["id"]).due_at
    assert due == datetime(2030, 11, 30, 23, 59, tzinfo=ZoneInfo("Europe/Athens"))
    wrong = cast.client("admin").post(
        cast.page(cast.A, "office/obligations/create/"),
        {"title": "SYNTHETIC", "action_text": "SYNTHETIC", "due_date": "2026-13-01"},
        headers=JSON,
    )
    assert wrong.status_code == 400


# OFFICE-06: the Windows app ----------------------------------------------------------------------------------------


def test_the_windows_app_is_offered_only_once_its_file_is_configured(cast, settings, tmp_path):
    settings.WINDOWS_APP_FILE = ""
    first = invite(cast)
    invitation_id, _ = link_parts(first["activation_url"])
    assert Browser().get("/app/windows/").status_code == 404
    windows = (
        Browser()
    )  # a browser on Windows: only its page offers the app (accounts.services.app_only_here)
    windows.client.defaults["HTTP_USER_AGENT"] = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/141.0.0.0"
    assert 'href="/app/windows/"' not in windows.get(f"/activate/{invitation_id}/").content.decode()
    app = tmp_path / "TechmerionOne.msix"
    app.write_bytes(b"PK SYNTHETIC-WINDOWS-APP")
    settings.WINDOWS_APP_FILE = str(app)
    response = Browser().get("/app/windows/")
    assert response.status_code == 200 and b"".join(response.streaming_content) == b"PK SYNTHETIC-WINDOWS-APP"
    assert 'filename="TechmerionOne.msix"' in response["Content-Disposition"]
    assert response["Content-Type"] == "application/msix"
    assert 'href="/app/windows/"' in windows.get(f"/activate/{invitation_id}/").content.decode()
    assert 'href="/app/windows/"' not in Browser().get(f"/activate/{invitation_id}/").content.decode()
    address = world.unique_email("windows")
    invite(cast, email=address)
    assert "Λήψη της εφαρμογής για Windows" in emailed(address)[0].body


# OFFICE-07: explanations behind an ⓘ -----------------------------------------------------------------------------


def test_an_explanation_is_a_button_that_screen_readers_read_with_its_text(cast):
    html = engines["django"].from_string('{% tip "SYNTHETIC explanation" %}').render({})
    ident = re.search(r'aria-describedby="(tip-[0-9a-f]+)"', html).group(1)
    assert 'type="button"' in html and f'id="{ident}"' in html and 'role="tooltip"' in html
    assert "SYNTHETIC explanation" in html


# OFFICE-08: «Νέα αναφορά» asks no JSON -----------------------------------------------------------------------------


def report_text(cast):
    return f"ΑΦΜ: {cast.A.afm}\nΠερίοδος 2026-09\nSYNTHETIC ισοζύγιο".encode()


def from_form(cast, who="admin", raw=None, name=None, **fields):
    raw = raw or report_text(cast)
    data = {
        "file": SimpleUploadedFile(name or f"{cast.A.afm}_2026-09_isozygio.txt", raw),
        "title": "Ισοζύγιο Σεπτεμβρίου",
        "period": "2026-09",
        "category": "report",
        **fields,
    }
    return cast.client(who).post(cast.page(cast.A, "office/publish/upload/"), data, headers=JSON)


def submission(cast, item):
    with tenant_context(cast.A.id):
        return Submission.objects.select_related("deliverable").get(id=item)


def test_the_publish_page_asks_a_title_a_period_and_a_kind_not_json(cast):
    html = cast.client("admin").get(cast.page(cast.A, "office/publish/")).content.decode()
    assert 'name="metadata"' not in html and 'name="title"' in html and 'name="period"' in html
    assert (
        'value="payroll"' in html and f"{cast.A.afm}_" in html
    )  # the example file name carries the client's AFM


def test_a_report_from_the_form_carries_the_clients_afm_and_the_files_digest(cast, jobs):
    raw = report_text(cast)
    response = from_form(cast, raw=raw)
    assert response.status_code == 201, response.content
    item = submission(cast, response.json()["id"])
    assert item.expected_afm == cast.A.afm and item.period == "2026-09"
    assert item.expected_sha256 == hashlib.sha256(raw).hexdigest()
    assert item.deliverable.title == "Ισοζύγιο Σεπτεμβρίου" and item.deliverable.right == "reports"
    jobs.run()  # the virus scan and the scripted checks: the AFM and the period are found, the AI check is next
    assert submission(cast, item.id).status == "awaiting_ai", submission(cast, item.id).script_checks
    again = from_form(cast, raw=raw)
    assert again.status_code == 200 and again.json()["id"] == str(
        item.id
    )  # the same file twice is one submission
    newer = from_form(cast, raw=raw + b" v2")
    assert (
        newer.status_code == 201
        and submission(cast, newer.json()["id"]).deliverable_id == item.deliverable_id
    )


def test_payroll_from_the_form_is_read_only_with_the_payroll_right(cast):
    response = from_form(cast, category="payroll", title="Μισθοδοσία Σεπτεμβρίου")
    assert response.status_code == 201, response.content
    assert submission(cast, response.json()["id"]).deliverable.right == "payroll"
    assert from_form(cast, who="clerk", category="payroll", raw=b"SYNTHETIC other").status_code in (403, 404)
    html = cast.client("clerk").get(cast.page(cast.A, "office/publish/")).content.decode()
    assert 'value="payroll"' not in html and 'value="report"' in html


def test_the_form_refuses_a_missing_title_a_wrong_period_or_kind(cast):
    assert from_form(cast, title="   ").status_code == 400
    assert from_form(cast, period="2026-13").status_code == 400
    assert from_form(cast, category="SYNTHETIC").status_code == 400


def html(cast, who, path):
    return cast.client(who).get(cast.page(cast.A, path)).content.decode()


# OFFICE-09: «Αποστολές» shows a notice once, whoever and however it went, the client's apart from the office's ------


def test_a_notice_is_one_row_whoever_and_however_it_went(cast):
    assert (
        post(
            cast, "admin", "office/decisions/", {"title": "SYNTHETIC regime", "proposal": "SYNTHETIC"}
        ).status_code
        == 201
    )
    send(cast, "owner_a", "SYNTHETIC question")
    with tenant_context(cast.A.id):
        sent = list(
            Notification.objects.filter(event_key__startswith="decision:").select_related("recipient")
        )
    assert len(sent) > 1  # several people and channels...
    response = cast.client("admin").get(cast.page(cast.A, "office/reminders/"))
    to_client, to_office = response.context["to_client"], response.context["to_office"]
    decision = [row for row in to_client if row["kind"] == "decision"]
    assert len(decision) == 1  # ...one row
    assert decision[0]["people"] == sorted({item.recipient.email for item in sent})
    assert {channel["channel"] for channel in decision[0]["channels"]} == {item.channel for item in sent}
    asked = [row for row in to_office if row["kind"] == "message"]
    assert len(asked) == 1 and not [row for row in to_client if row["kind"] == "message"]
    assert response.content.decode().count("Διαβάστε την πρόταση του γραφείου") == 1


def test_sending_reminders_now_says_how_many_were_made(cast):
    """It said they were sent; they wait for the courier and quiet hours like any notice."""
    assert (
        post(cast, "admin", "office/reminders/run/").json()["message"]
        == "Δεν ετοιμάστηκε καμία νέα υπενθύμιση."
    )
    due = (timezone.localdate() + timedelta(days=10)).isoformat()
    created = post(
        cast,
        "admin",
        "office/obligations/create/",
        {"title": "SYNTHETIC", "action_text": "SYNTHETIC", "due_date": due},
    )
    with tenant_context(cast.A.id):
        Obligation.objects.filter(id=created.json()["id"]).update(
            next_reminder_at=timezone.now() - timedelta(minutes=1)
        )
    assert post(cast, "admin", "office/reminders/run/").json()["message"] == (
        "Ετοιμάστηκε 1 υπενθύμιση. Φεύγουν με τις υπόλοιπες ειδοποιήσεις, εκτός ωρών ησυχίας."
    )
    with tenant_context(cast.A.id):  # the same reminder made again gives nobody anything new: none is counted
        Obligation.objects.filter(id=created.json()["id"]).update(
            next_reminder_at=timezone.now() - timedelta(minutes=1)
        )
    assert (
        post(cast, "admin", "office/reminders/run/").json()["message"]
        == "Δεν ετοιμάστηκε καμία νέα υπενθύμιση."
    )


# OFFICE-10: alerts grouped by what they are about, each saying what to do and where ---------------------------------


def test_alerts_are_grouped_and_each_says_what_to_do_and_where(cast):
    item = from_form(cast).json()["id"]
    with tenant_context(cast.A.id):
        lock_audit_chain()
        raise_alert("publication_exception", "submission", item, "afm_missing")
        raise_alert("invitation_reused", "membership", cast.members[("helper", "A")].id)
    admin = html(cast, "admin", "office/alerts/")
    assert admin.index('<span class="kind file">Αναφορές</span>') < admin.index("Συσκευές και πρόσβαση")
    assert admin.count("Τι κάνετε") == 2 and "το αρχείο δεν γράφει τον ΑΦΜ" in admin
    assert f"/b/{cast.A.id}/office/publish/{item}/" in admin and "Άνθρωποι &amp; συσκευές →" in admin
    clerk = html(cast, "clerk", "office/alerts/")  # the people page is an administrator's
    assert clerk.count("Τι κάνετε") == 2 and "Άνθρωποι &amp; συσκευές →" not in clerk


# OFFICE-11: the management page: switches, rules, the history check, topics with rights -----------------------------


def test_a_switch_counts_as_ticked_only_when_its_box_is_ticked(cast):
    path, admin = cast.page(cast.A, "office/admin/security/"), cast.client("admin")
    ticked = admin.post(
        path,
        {"read_only": ["false", "true"], "ai_paused": "false", "channels": ["inapp", "email"]},
        headers=JSON,
    )
    assert ticked.status_code == 200, ticked.content
    with tenant_context(cast.A.id):
        flags = BusinessSettings.objects.get()
        assert flags.read_only and not flags.ai_paused and flags.channels == ["email", "inapp"]
    assert admin.post(path, {"read_only": "false", "channels": "inapp"}, headers=JSON).status_code == 200
    with tenant_context(cast.A.id):
        flags = BusinessSettings.objects.get()
        assert not flags.read_only and flags.channels == ["inapp"]


def test_a_settings_page_opened_before_another_administrators_change_changes_nothing(cast):
    """The form sends every switch as its page showed it, so a page drawn
    before another administrator's change lifted «Μόνο ανάγνωση» and brought the email channel back."""
    mark = re.compile(r'name="seen" value="([^"]*)"')
    seen = mark.search(html(cast, "admin", "office/admin/"))[1]
    form = {
        "read_only": "false",
        "downloads_paused": "false",
        "ai_paused": "false",
        "voice_replies": "false",
        "channels": ["inapp", "email"],
    }
    # Meanwhile, in another view: read-only on, email off.
    assert (
        post(cast, "admin", "office/admin/security/", {"read_only": True, "channels": "inapp"}).status_code
        == 200
    )
    stale = post(cast, "admin", "office/admin/security/", {**form, "seen": seen})
    assert stale.status_code == 409 and stale.json()["error"] == "settings_changed"
    assert "Ανανεώστε τη σελίδα" in stale.json()["message"]
    with tenant_context(cast.A.id):
        flags = BusinessSettings.objects.get()
        assert flags.read_only and flags.channels == ["inapp"]
    fresh = mark.search(html(cast, "admin", "office/admin/"))[1]
    assert fresh != seen
    lifted = post(cast, "admin", "office/admin/security/", {**form, "channels": ["inapp"], "seen": fresh})
    assert lifted.status_code == 200  # from a page that shows it on, read-only is lifted, also while it is on
    with tenant_context(cast.A.id):
        flags = BusinessSettings.objects.get()
        assert not flags.read_only and flags.channels == ["inapp"]


def test_a_rights_form_opened_before_another_change_changes_nothing(cast):
    """A person's rights form sends every box as its page showed it, so a page opened before
    another owner's or administrator's change gave back the right that had just been taken away."""
    helper = cast.members[("helper", "A")].id
    path = f"people/{helper}/rights/"
    mark = re.compile(rf'/people/{helper}/rights/"[^>]*>.*?name="seen" value="([^"]*)"', re.S)

    def rights():
        with tenant_context(cast.A.id):
            return Membership.objects.get(id=helper).rights

    seen = mark.search(html(cast, "owner_a", "people/"))[1]
    assert seen.endswith(":documents,messages")
    # Meanwhile, in another view: «Μηνύματα» is taken away.
    assert post(cast, "owner_a", path, {"rights": ["documents"]}).status_code == 200
    stale = post(cast, "owner_a", path, {"rights": ["documents", "messages"], "seen": seen})
    assert stale.status_code == 409 and stale.json()["error"] == "access_changed_meanwhile"
    assert "Ανανεώστε τη σελίδα" in stale.json()["message"]
    assert rights() == ["documents"]
    fresh = mark.search(html(cast, "owner_a", "people/"))[1]
    assert fresh != seen
    assert (
        post(cast, "owner_a", path, {"rights": ["documents", "messages"], "seen": fresh}).status_code == 200
    )
    assert rights() == ["documents", "messages"]


def test_a_staff_access_form_opened_before_another_administrators_change_changes_nothing(cast):
    """«Πρόσβαση γραφείου» on a client's page, the same way: saved from a page opened before
    another administrator took the client from a member of staff, it gave the client back."""
    clerk = str(FirmStaff.objects.get(person=cast.clerk).id)
    admin = cast.client("admin")
    mark = re.compile(rf'name="staff_id" value="{clerk}".*?name="seen" value="([^"]*)"', re.S)

    def shown():
        return mark.search(admin.get(cast.page(cast.A, "office/access/")).content.decode())[1]

    seen = shown()
    assert seen
    here = {"staff_id": clerk, "business_id": str(cast.A.id)}
    # Meanwhile, in another view: the client is taken from the clerk.
    assert admin.post("/office/assignments/", {**here, "revoke": "true"}, headers=JSON).status_code == 200
    stale = admin.post("/office/assignments/", {**here, "rights": ["documents"], "seen": seen}, headers=JSON)
    assert stale.status_code == 409 and stale.json()["error"] == "access_changed_meanwhile"
    assert "Ανανεώστε τη σελίδα" in stale.json()["message"]
    assert cast.client("clerk").get(cast.page(cast.A, "office/")).status_code in (401, 403, 404)
    assert shown() == ""  # a page made now shows no access, and its form gives it
    back = admin.post("/office/assignments/", {**here, "rights": ["documents"], "seen": ""}, headers=JSON)
    assert back.status_code == 201, back.content
    assert back.json()["seen"] == shown() != seen
    assert cast.client("clerk").get(cast.page(cast.A, "office/")).status_code == 200


def test_a_report_whose_file_was_deleted_is_not_among_the_clients_latest_reports(cast):
    """The client's office page listed among the latest reports one whose file had been
    deleted; its link opened nothing."""
    from apps.documents.models import Document
    from tests.support.content import report

    report(cast.A, title="SYNTHETIC kept report")
    gone = report(cast.A, title="SYNTHETIC deleted report", period="2026-08")
    shown = html(cast, "admin", "office/")
    assert "SYNTHETIC kept report" in shown and "SYNTHETIC deleted report" in shown
    with tenant_context(cast.A.id):
        Document.objects.filter(id=gone.document_id).update(purged_at=timezone.now())
    shown = html(cast, "admin", "office/")
    assert "SYNTHETIC kept report" in shown and "SYNTHETIC deleted report" not in shown


def test_opening_a_notice_does_not_count_the_office_again(cast, monkeypatch):
    """Opening a notice, and «όλες διαβασμένες», counted every client's numbers again,
    though nothing they change is counted (as the read receipt)."""
    import core.digest

    send(cast, "admin", "SYNTHETIC answer")
    with tenant_context(cast.A.id):
        item = Notification.objects.filter(recipient=cast.owner_a, channel="inapp").first()
    assert item is not None
    counted, refresh = [], core.digest.refresh_after_change
    monkeypatch.setattr(core.digest, "refresh_after_change", lambda: (counted.append(1), refresh())[1])
    assert post(cast, "owner_a", f"notifications/{item.id}/open/").status_code == 200
    assert post(cast, "owner_a", "notifications/read-all/").status_code == 200
    assert counted == []
    send(cast, "owner_a", "SYNTHETIC question")  # the patch does count what is counted
    assert counted == [1]


def test_the_management_page_shows_the_rules_and_checks_the_history(cast):
    shown = html(cast, "admin", "office/admin/")
    assert "έως 2" in shown and "μία χρήση · 3 ημέρες" in shown and "30 ημέρες · δεν ισχύει ακόμη" in shown
    assert 'type="checkbox" name="read_only"' in shown and 'name="channels" value="email"' in shown
    assert f'data-audit-verify="/b/{cast.A.id}/office/audit/verify/"' in shown
    checked = cast.client("admin").get(cast.page(cast.A, "office/audit/verify/"), headers=JSON).json()
    assert checked["valid"] is True
    assert cast.client("clerk").get(cast.page(cast.A, "office/admin/")).status_code == 403


def test_only_an_administrator_adds_or_withdraws_the_approved_answers_drafts_read(cast):
    # The page is the administrator's, and so are its two actions.
    admin, clerk = cast.client("admin"), cast.client("clerk")
    made = admin.post(
        cast.page(cast.A, "office/knowledge/"),
        {"title": "SYNTHETIC", "body": "SYNTHETIC answer"},
        headers=JSON,
    )
    assert made.status_code == 201
    item = made.json()["id"]
    assert (
        clerk.post(
            cast.page(cast.A, "office/knowledge/"),
            {"title": "SYNTHETIC clerk", "body": "SYNTHETIC"},
            headers=JSON,
        ).status_code
        == 403
    )
    assert (
        clerk.post(cast.page(cast.A, f"office/knowledge/{item}/withdraw/"), headers=JSON).status_code == 403
    )
    with tenant_context(cast.A.id):
        assert list(KnowledgeItem.objects.values_list("title", "approved")) == [("SYNTHETIC", True)]


def test_a_topic_takes_its_rights_from_checkboxes(cast):
    path, admin = cast.page(cast.A, "office/topics/"), cast.client("admin")
    assert (
        admin.post(
            path,
            {"name": "SYNTHETIC topic", "rights": ["reports", "documents"], "enabled": "on"},
            headers=JSON,
        ).status_code
        == 200
    )
    assert (
        admin.post(path, {"name": "SYNTHETIC single", "rights": "reports"}, headers=JSON).status_code == 200
    )
    with tenant_context(cast.A.id):
        topics = {topic.name: topic for topic in AutoAnswerTopic.objects.all()}
    assert topics["SYNTHETIC topic"].rights == ["reports", "documents"] and topics["SYNTHETIC topic"].enabled
    assert topics["SYNTHETIC single"].rights == ["reports"] and not topics["SYNTHETIC single"].enabled
    assert "Για όποιον βλέπει: αναφορές, έγγραφα" in html(cast, "admin", "office/admin/")


# OFFICE-12: approvals, decisions and updates are added from the client's page ---------------------------------------


def test_the_client_page_offers_every_form_with_the_clients_choices(cast):
    admin = cast.client("admin")
    pages = {part: admin.get(cast.page(cast.A, f"office/{part}/")) for part in ("dates", "approvals", "news")}
    shown = "".join(page.content.decode() for page in pages.values())
    for action in ("office/obligations/create/", "approvals/create/", "office/decisions/", "office/updates/"):
        assert f'action="/b/{cast.A.id}/{action}"' in shown, action
    assert 'name="kads" required value="6920"' in shown  # the client's KAD codes, already written
    approvers = {member.person.email for member in pages["approvals"].context["approvers"]}
    assert cast.owner_a.email in approvers and not {cast.helper.email, cast.admin.email} & approvers


ONCE_FORMS = {
    "approvals/create/": {
        "kind": "office_prepared",
        "title": "SYNTHETIC VAT return",
        "description": "SYNTHETIC check the return",
        "document_id": "",
        "authority": "taxisnet",
        "period": "2026-09",
    },
    "office/decisions/": {"title": "SYNTHETIC proposal", "proposal": "SYNTHETIC words of the proposal"},
    "office/updates/": {"kind": "news", "title": "SYNTHETIC news", "body": "SYNTHETIC body", "kads": "6920"},
    "office/knowledge/": {"title": "SYNTHETIC question", "body": "SYNTHETIC answer"},
}


@pytest.mark.parametrize("route", ONCE_FORMS)
def test_a_form_sent_again_after_a_lost_answer_makes_its_record_once(cast, route):
    """The office's page lost the answer to a filing request and offered to send it again;
    the client then had two requests with the same words, refused one and agreed to the other, and the office read
    both. A decision proposal, an update and an approved answer were made twice the same way, each with its notices.
    The form's code (send_code) makes the second sending the first one's record; other words under that code are
    refused; a new code is a new sending."""
    from apps.ai_jobs.models import AIJob, KnowledgeItem
    from apps.decisions.models import Decision
    from apps.updates.models import UpdateItem

    model = {
        "approvals/create/": Approval,
        "office/decisions/": Decision,
        "office/updates/": UpdateItem,
        "office/knowledge/": KnowledgeItem,
    }[route]
    fields = dict(ONCE_FORMS[route])
    if route == "approvals/create/":
        fields["approver"] = cast.owner_a.pk
    assert f'action="/b/{cast.A.id}/{route}" data-async>' in "".join(
        html(cast, "admin", f"office/{part}/") for part in ("approvals", "news", "admin")
    )

    def made():
        with tenant_context(cast.A.id):
            return (
                model.objects.count(),
                Notification.objects.count(),
                AIJob.objects.count(),
                AuditEvent.objects.count(),
            )

    code = "synthetic-code-of-one-page"
    first = post(cast, "admin", route, {**fields, "client_reference": code})
    assert first.status_code == 201, first.content
    once = made()
    assert once[0] == 1
    again = post(cast, "admin", route, {**fields, "client_reference": code})
    assert again.status_code == 200 and again.json() == first.json()  # the same record, page and words
    assert made() == once  # no second record, notice, job or entry in the history
    changed = post(
        cast, "admin", route, {**fields, "title": "SYNTHETIC other words", "client_reference": code}
    )
    assert (changed.status_code, changed.json()["error"]) == (409, "form_sent_before")
    assert "Ανανεώστε τη σελίδα" in changed.json()["message"] and made() == once
    if route != "office/knowledge/":  # the same code from another person's page is that person's own sending
        other = post(cast, "clerk", route, {**fields, "client_reference": code})
        assert other.status_code == 201 and other.json()["id"] != first.json()["id"], other.content
    fresh = post(cast, "admin", route, {**fields, "client_reference": "synthetic-code-of-the-next-page"})
    assert fresh.status_code == 201 and fresh.json()["id"] != first.json()["id"]
    bare = [post(cast, "admin", route, fields) for _ in range(2)]  # no code, as a script sends: each its own
    assert [answer.status_code for answer in bare] == [201, 201]
    assert bare[0].json()["id"] != bare[1].json()["id"]
    too_long = post(cast, "admin", route, {**fields, "client_reference": "x" * 101})
    assert (too_long.status_code, too_long.json()["error"]) == (400, "invalid_client_reference")


def test_a_filing_request_sent_twice_leaves_the_client_one_answer_to_give(cast):
    """F6, as the client met it: one request to agree to or refuse, whatever the office's page did after its answer
    was lost."""
    fields = {
        **ONCE_FORMS["approvals/create/"],
        "approver": cast.owner_a.pk,
        "client_reference": "synthetic-code",
    }
    first, again = (post(cast, "admin", "approvals/create/", fields) for _ in range(2))
    assert (first.status_code, again.status_code) == (201, 200)
    shown = html(cast, "owner_a", "business/")
    assert shown.count("/decide/") == 1
    with tenant_context(cast.A.id):
        item = Approval.objects.get()
        assert (
            Notification.objects.filter(
                recipient=cast.owner_a, channel="inapp", event_key__startswith="approval:"
            ).count()
            == 1
        )
    answer = {"decision": "approved", "version": item.version, "digest": item.authorisation_digest}
    assert post(cast, "owner_a", f"approvals/{item.id}/decide/", answer).status_code == 200
    assert (
        post(cast, "owner_a", f"approvals/{item.id}/decide/", {**answer, "decision": "rejected"}).status_code
        == 409
    )


def test_an_approval_from_the_form_reaches_the_client_and_shows_as_waiting(cast):
    form = {
        "kind": "office_prepared",
        "title": "SYNTHETIC VAT return",
        "approver": str(cast.owner_a.pk),
        "description": "SYNTHETIC check the return",
        "document_id": "",
        "authority": "taxisnet",
        "period": "2026-09",
    }
    response = cast.client("admin").post(cast.page(cast.A, "approvals/create/"), form, headers=JSON)
    assert response.status_code == 201, response.content
    assert response.json()["redirect"] == f"/b/{cast.A.id}/office/approvals/"
    with tenant_context(cast.A.id):
        item = Approval.objects.get(id=response.json()["id"])
        assert (item.kind, item.authority, item.period) == ("office_prepared", "taxisnet", "2026-09")
        assert Notification.objects.filter(
            recipient=cast.owner_a, event_key__startswith=f"approval:{item.id}"
        ).exists()
    shown = html(cast, "admin", "office/approvals/")
    assert "SYNTHETIC VAT return" in shown and "Περιμένει τον πελάτη" in shown
    plain = cast.client("admin").post(
        cast.page(cast.A, "approvals/create/"),
        {**form, "title": "SYNTHETIC plain", "authority": ""},
        headers=JSON,
    )
    assert plain.status_code == 201
    with tenant_context(cast.A.id):
        assert Approval.objects.get(id=plain.json()["id"]).authority == ""


def test_a_clients_own_request_returns_to_the_clients_page(cast):
    asked = post(
        cast,
        "owner_a",
        "approvals/create/",
        {"approver": cast.rep.pk, "kind": "internal", "title": "SYNTHETIC"},
    )
    assert asked.status_code == 201, asked.content
    assert asked.json()["redirect"] == f"/b/{cast.A.id}/business/#approval-{asked.json()['id']}"


def test_an_approval_between_the_clients_own_people_stays_off_the_office_page(cast):
    """The office's page for a client lists the approvals the office follows (followed_approvals), as the
    client's pages do for their people; one the client's people asked of each other stays theirs."""
    between = post(
        cast,
        "owner_a",
        "approvals/create/",
        {"approver": cast.rep.pk, "kind": "internal", "title": "SYNTHETIC between partners"},
    )
    assert between.status_code == 201, between.content
    asked = cast.client("admin").post(
        cast.page(cast.A, "approvals/create/"),
        {
            "kind": "office_prepared",
            "title": "SYNTHETIC asked by the office",
            "approver": str(cast.owner_a.pk),
            "description": "",
            "document_id": "",
            "authority": "",
            "period": "2026-09",
        },
        headers=JSON,
    )
    assert asked.status_code == 201, asked.content
    shown = html(cast, "admin", "office/approvals/")
    assert "SYNTHETIC asked by the office" in shown and "SYNTHETIC between partners" not in shown


def test_a_waiting_approval_shows_however_many_were_settled_since(cast):
    """The page took the 30 newest approvals and then the waiting ones among them, so 30 settled since hid one
    still waiting."""
    with tenant_context(cast.A.id):
        Approval.objects.create(
            title="SYNTHETIC still waiting", requested_by=cast.admin, approver=cast.owner_a
        )
        for n in range(31):
            item = Approval.objects.create(
                title=f"SYNTHETIC settled {n}",
                requested_by=cast.admin,
                approver=cast.owner_a,
                decision="approved",
            )
            # Windows' clock ticks every ~16 ms, so rows made in one burst can share a time; give each its own.
            Approval.objects.filter(id=item.id).update(created_at=item.created_at + timedelta(seconds=n + 1))
    shown = html(cast, "admin", "office/approvals/")
    assert "SYNTHETIC still waiting" in shown and "SYNTHETIC settled 30" in shown


def test_reports_a_person_may_not_read_never_hide_those_they_may(cast):
    """The page took the 20 newest reports and then those this person may read, so 20 payroll reports since hid
    every other report from a member of staff without payroll."""
    from tests.support.content import report

    report(cast.A, title="SYNTHETIC readable")
    for n in range(21):
        report(cast.A, title=f"SYNTHETIC payroll {n}", right="payroll")
    shown = html(cast, "clerk", "office/")
    assert "SYNTHETIC readable" in shown and "SYNTHETIC payroll" not in shown


def test_an_update_past_its_date_is_not_shown_as_seen(cast):
    """An update whose date passed was still labelled «Ο πελάτης τη βλέπει»; the client no longer sees it."""
    with tenant_context(cast.A.id):
        UpdateItem.objects.create(
            title="SYNTHETIC closed programme",
            kind="funding",
            status="published",
            expires_at=timezone.now() - timedelta(days=1),
        )
    shown = html(cast, "admin", "office/news/")
    assert "SYNTHETIC closed programme" in shown and "Έληξε" in shown and "Ο πελάτης τη βλέπει" not in shown


def test_the_start_page_counts_a_client_under_its_lock_as_every_write_does(cast, monkeypatch):
    """A client counted on reading (no numbers kept yet, or kept for other rights) was counted without the lock
    every write holds, so a change committing meanwhile could be overwritten with older numbers."""
    import apps.audit.services
    import core.digest
    from apps.businesses.models import OfficeDigest

    with tenant_context(cast.A.id):
        OfficeDigest.objects.all().delete()
    order, lock, refresh = [], apps.audit.services.lock_audit_chain, core.digest.refresh
    monkeypatch.setattr(apps.audit.services, "lock_audit_chain", lambda: (order.append("lock"), lock())[1])
    monkeypatch.setattr(core.digest, "refresh", lambda *a, **k: (order.append("count"), refresh(*a, **k))[1])
    assert cast.client("admin").get("/office/").status_code == 200
    assert "count" in order and order[order.index("count") - 1] == "lock"


def test_a_departed_clerk_is_not_offered_for_a_task(cast):
    """Deactivated staff keep their memberships for a return; the inbox offered them, and saving failed."""
    from apps.businesses.services import deactivate_staff

    send(cast, "owner_a", "SYNTHETIC question")
    offered = html(cast, "admin", "office/inbox/")
    assert f'value="{cast.clerk.pk}"' in offered
    deactivate_staff(cast.admin, FirmStaff.objects.get(person=cast.clerk).id)
    assert f'value="{cast.clerk.pk}"' not in html(cast, "admin", "office/inbox/")


def test_a_recordings_transcript_is_shown_from_the_recording_and_goes_with_it(cast):
    """The transcript was kept twice, on the task and on the recording; now once, on the recording."""
    from apps.ai_jobs.services import apply_result, enqueue
    from apps.messaging.models import Task
    from apps.relay.services import purge
    from tests.support.content import stored, wav

    voice = stored(cast.A, "SYNTHETIC-voice.wav", raw=wav(), source="client", uploaded_by=cast.owner_a)
    with tenant_context(cast.A.id):
        Task.objects.create(business_id=cast.A.id, document=voice, title="SYNTHETIC recording")
        apply_result(enqueue("transcribe", "document", voice.id, {}), {"text": "SYNTHETIC spoken words"})
    assert "SYNTHETIC spoken words" in html(cast, "admin", "office/inbox/")
    with tenant_context(cast.A.id):
        purge("file", type(voice).objects.get(id=voice.id), "relay_deadline")
    assert "SYNTHETIC spoken words" not in html(cast, "admin", "office/inbox/")


def test_a_read_receipt_is_not_counted_again_and_a_question_is(cast, monkeypatch):
    """Every receipt (sixty for a page scrolled through) and every empty AI claim counted the client again,
    though nothing they change is counted."""
    import core.digest

    counted, refresh = [], core.digest.refresh_after_change
    monkeypatch.setattr(core.digest, "refresh_after_change", lambda: (counted.append(1), refresh())[1])
    answer = send(cast, "admin", "SYNTHETIC answer")
    assert counted == [1]
    assert post(cast, "owner_a", f"messages/{answer}/read/").status_code == 200
    assert counted == [1]


def test_a_decision_and_an_update_from_the_forms(cast):
    decided = cast.client("admin").post(
        cast.page(cast.A, "office/decisions/"),
        {"title": "SYNTHETIC regime", "proposal": "SYNTHETIC reasons"},
        headers=JSON,
    )
    assert (
        decided.status_code == 201
        and decided.json()["redirect"] == f"/b/{cast.A.id}/office/approvals/#decisions"
    )
    funding = {
        "kind": "funding",
        "title": "SYNTHETIC programme",
        "body": "SYNTHETIC body",
        "kads": "69.20, 47",
        "expires_at": (timezone.localdate() + timedelta(days=30)).isoformat(),
        "source_url": "",
    }
    created = cast.client("admin").post(cast.page(cast.A, "office/updates/"), funding, headers=JSON)
    assert created.status_code == 201, created.content
    with tenant_context(cast.A.id):
        item = UpdateItem.objects.get(id=created.json()["id"])
        assert item.kads == ["47", "6920"] and item.status == "review" and item.expires_at
    late = cast.client("admin").post(
        cast.page(cast.A, "office/updates/"), {**funding, "expires_at": ""}, headers=JSON
    )
    assert late.status_code == 400 and late.json()["error"] == "funding_needs_deadline"
    shown = html(cast, "admin", "office/approvals/") + html(cast, "admin", "office/news/")
    assert "SYNTHETIC regime" in shown and "SYNTHETIC programme" in shown and "Ελέγχεται" in shown


# OFFICE-13: up to 500 clients: the start page reads kept numbers, the same queries however many -


def more_clients(cast, names):
    """Clients of firm 1 handled by the admin from their phone, counted as a new client is (provision_business)."""
    from core.digest import refresh

    made = []
    for name in names:
        business = world.business(cast.firm, name, str(uuid.uuid4().int)[:9])
        world.member(business, cast.admin, "admin", world.ALL)
        with tenant_context(business.id):
            refresh()
        made.append(business)
    return made


def queries(client, path):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    with CaptureQueriesContext(connection) as captured:
        assert client.get(path).status_code == 200
    return len(captured)


def office_row(cast, who, business):
    rows = cast.client(who).get("/office/", headers=JSON).json()["clients"]
    return next(row for row in rows if row["id"] == str(business.id))


def test_the_start_page_and_the_send_page_read_as_much_for_three_clients_as_for_thirty_three(cast):
    admin = cast.client("admin")
    more_clients(cast, ["SYNTHETIC One"])
    admin.get("/office/")  # A and B, made before the counts existed, are counted on the first visit
    few = queries(admin, "/office/"), queries(admin, "/office/send/")
    more_clients(cast, [f"SYNTHETIC Client {i:02d}" for i in range(30)])
    assert (queries(admin, "/office/"), queries(admin, "/office/send/")) == few
    assert len(admin.get("/office/", headers=JSON).json()["clients"]) == 33


def test_the_start_page_counts_only_what_each_person_may_open(cast):
    """A payroll question, a payroll deadline running late and its alert: the admin counts them, the clerk (no payroll
    right) does not, exactly as the inbox, the deadlines and the alerts show them to each."""
    send(cast, "owner_a", "SYNTHETIC payroll question", required_right="payroll")
    send(cast, "owner_a", "SYNTHETIC plain question")
    with tenant_context(cast.A.id):
        lock_audit_chain()
        late = Obligation.objects.create(
            title="SYNTHETIC ΦΜΥ", right="payroll", due_at=timezone.now() - timedelta(days=1)
        )
        Obligation.objects.create(title="SYNTHETIC ΦΠΑ", due_at=timezone.now() - timedelta(days=1))
        raise_alert("obligation_overdue", "obligation", late.id, "r1")
        from core.digest import refresh

        refresh()
    admin, clerk = office_row(cast, "admin", cast.A), office_row(cast, "clerk", cast.A)
    assert (admin["task_count"], admin["deadlines"]["late"], admin["alert_count"]) == (2, 2, 1)
    assert (clerk["task_count"], clerk["deadlines"]["late"], clerk["alert_count"]) == (1, 1, 0)
    inbox = html(cast, "clerk", "office/inbox/")
    assert "SYNTHETIC plain question" in inbox and "SYNTHETIC payroll question" not in inbox


def test_a_change_from_a_clients_page_shows_on_the_start_page_at_once(cast):
    before = office_row(cast, "admin", cast.A)["task_count"]
    send(cast, "owner_a", "SYNTHETIC new question")  # the client's message is a task for the office
    assert office_row(cast, "admin", cast.A)["task_count"] == before + 1
    from apps.messaging.models import Task

    with tenant_context(cast.A.id):
        task = Task.objects.exclude(status__in=["answered", "closed"]).latest("created_at")
    closed = post(
        cast,
        "admin",
        f"office/tasks/{task.id}/assign/",
        task_form(cast, task, owner=cast.admin.pk, status="closed"),
    )
    assert closed.status_code == 200, closed.content
    assert office_row(cast, "admin", cast.A)["task_count"] == before


def test_the_inbox_shows_a_draft_waiting_with_no_task_open_or_finished(cast):
    """`who` was imported inside the task loop, so a draft with no task to list ended in a 500."""
    from apps.messaging.models import DraftReply, Task
    from core.runtime import encrypt_text

    question = send(cast, "owner_a", "SYNTHETIC question with a draft")
    with tenant_context(cast.A.id):
        Task.objects.all().delete()
        draft = DraftReply.objects.create(message_id=question, status="review", source_snapshot={})
        draft.body_enc = encrypt_text("SYNTHETIC draft answer", "draft", cast.A.id, draft.id)
        draft.save(update_fields=["body_enc"])
    assert "SYNTHETIC draft answer" in html(cast, "admin", "office/inbox/")


def test_the_inbox_shows_the_oldest_open_tasks_and_says_how_many_more_wait(cast, monkeypatch):
    """Every open task was read and decrypted on each load, and a reply written in the conversation leaves its task
    open. The page shows the oldest up to its limit, counts the rest without reading them, and the next ones show as
    these close."""
    from apps.messaging.models import Task
    from core import views

    monkeypatch.setattr(views, "INBOX_OPEN", 2)
    asked = [send(cast, "owner_a", f"SYNTHETIC question {n}") for n in range(4)]
    shown = html(cast, "admin", "office/inbox/")
    assert "SYNTHETIC question 0" in shown and "SYNTHETIC question 1" in shown
    assert "SYNTHETIC question 2" not in shown and "SYNTHETIC question 3" not in shown
    assert "Εμφανίζονται οι 2 παλαιότερες ανοιχτές εργασίες. Περιμένουν άλλες 2" in shown
    with tenant_context(cast.A.id):
        first = Task.objects.get(message_id=asked[0])
    closed = post(
        cast,
        "admin",
        f"office/tasks/{first.id}/assign/",
        task_form(cast, first, owner=cast.admin.pk, status="closed"),
    )
    assert closed.status_code == 200, closed.content
    shown = html(cast, "admin", "office/inbox/")
    assert "SYNTHETIC question 2" in shown and "Περιμένουν άλλες 1" in shown
    monkeypatch.setattr(views, "INBOX_OPEN", 100)
    assert "Περιμένουν άλλες" not in html(cast, "admin", "office/inbox/")


def drafted(cast, words="SYNTHETIC draft answer"):
    """A client's question, its task, and a draft waiting for review."""
    from apps.messaging.models import DraftReply, Task
    from core.runtime import encrypt_text

    question = send(cast, "owner_a", "SYNTHETIC question with a draft")
    with tenant_context(cast.A.id):
        draft = DraftReply.objects.create(message_id=question, status="review", source_snapshot={})
        draft.body_enc = encrypt_text(words, "draft", cast.A.id, draft.id)
        draft.save(update_fields=["body_enc"])
        return Task.objects.get(message_id=question), draft


def test_a_task_answered_or_closed_ends_its_drafts_and_draft_jobs(cast):
    """A clerk answered by hand and closed the task; the draft stayed sendable, and a late one was made."""
    from apps.ai_jobs.models import AIJob
    from apps.ai_jobs.services import still_allowed
    from apps.messaging.models import DraftReply

    task, draft = drafted(cast)
    closed = post(
        cast,
        "admin",
        f"office/tasks/{task.id}/assign/",
        task_form(cast, task, owner=cast.admin.pk, status="closed"),
    )
    assert closed.status_code == 200, closed.content
    sent = post(cast, "admin", f"office/drafts/{draft.id}/send/", {"version": 1})
    assert sent.status_code == 409
    with tenant_context(cast.A.id):
        assert DraftReply.objects.get(id=draft.id).status == "stale"
        job = AIJob.objects.filter(kind="draft_reply", subject_id=task.message_id).first()
        given(job is not None, "a client's question asks for a draft")
        assert not still_allowed(job)


def test_a_task_form_opened_before_the_task_changed_changes_nothing(cast):
    """A form opened before another view closed the task was accepted and reopened it, and
    the draft that had ended with the task was refused with the general sentence only."""
    from apps.messaging.models import DraftReply, Task

    task, draft = drafted(cast)
    assign = f"office/tasks/{task.id}/assign/"

    def shown():  # what this task's form on the inbox page sends back
        found = re.search(
            re.escape(f'tasks/{task.id}/assign/"') + '.*?name="seen" value="([^"]*)"',
            html(cast, "admin", "office/inbox/"),
            re.S,
        )
        given(found is not None, "the inbox shows the task with its form")
        return found.group(1)

    def status():
        with tenant_context(cast.A.id):
            return Task.objects.get(id=task.id).status

    before = shown()  # two views open the page
    closed = post(cast, "admin", assign, {"owner": cast.admin.pk, "status": "closed", "seen": before})
    # The answer says what the form has now seen and the new badge text, and nothing loads the page again.
    assert closed.status_code == 200 and closed.json() == {
        "assigned": True,
        "seen": shown(),
        "status_label": "Κλειστό",
    }, closed.content
    stale = post(cast, "admin", assign, {"owner": cast.admin.pk, "status": "in_progress", "seen": before})
    answer = stale.json()
    assert (stale.status_code, answer["error"]) == (409, "task_changed"), answer
    assert "Ανανεώστε" in answer["message"] and status() == "closed"
    unsaid = post(cast, "admin", assign, {"owner": cast.admin.pk, "status": "in_progress"})
    assert (unsaid.status_code, unsaid.json()["error"]) == (409, "task_changed") and status() == "closed"
    # The draft ended with the task: its refusal says so and what to do.
    sent = post(cast, "admin", f"office/drafts/{draft.id}/send/", {"version": 1})
    answer = sent.json()
    assert (sent.status_code, answer["error"]) == (409, "draft_question_done"), answer
    assert "κλείσει" in answer["message"] and "Ανανεώστε" in answer["message"]
    # Reopening on purpose, from a page that shows the task closed, still works; the draft stays ended, in words.
    fresh = shown()
    assert fresh != before
    reopened = post(cast, "admin", assign, {"owner": cast.admin.pk, "status": "in_progress", "seen": fresh})
    assert reopened.status_code == 200 and status() == "in_progress", reopened.content
    again = post(cast, "admin", f"office/drafts/{draft.id}/send/", {"version": 1})
    assert (again.status_code, again.json()["error"]) == (409, "draft_question_done"), again.content
    with tenant_context(cast.A.id):
        assert DraftReply.objects.get(id=draft.id).status == "stale"


def test_a_draft_that_changed_meanwhile_is_refused_in_words(cast):
    _task, draft = drafted(cast)
    sent = post(cast, "admin", f"office/drafts/{draft.id}/send/", {"version": 2})
    answer = sent.json()
    assert (sent.status_code, answer["error"]) == (409, "draft_conflict"), answer
    assert "προσχέδιο" in answer["message"] and "Ανανεώστε" in answer["message"]


def test_a_web_address_in_a_message_is_a_link_and_nothing_else_is(cast, settings):
    """An address in a message was plain text. Another site opens in a new window (the
    Windows app hands that to the computer's browser), a page of the app itself where the person is; everything else
    stays text."""
    from core.templatetags.labels import linked

    settings.PUBLIC_ORIGIN = "https://one.example.test"
    outside = '<a href="{0}" target="_blank" rel="noopener noreferrer">{0}</a>'
    assert linked("Δείτε https://www.aade.gr/myaadeapp.") == (
        "Δείτε " + outside.format("https://www.aade.gr/myaadeapp") + "."
    )
    assert linked("(http://example.test/a_(b)?x=1&y=2)") == (
        "(" + outside.format("http://example.test/a_(b)?x=1&amp;y=2") + ")"
    )
    assert linked("https://one.example.test/b/1/documents/ εδώ") == (
        '<a href="https://one.example.test/b/1/documents/">https://one.example.test/b/1/documents/</a> εδώ'
    )
    for words in (
        "<script>alert(1)</script> www.example.test",
        "javascript:alert(1) file:///c:/x ftp://example.test/x",
        "https://bank.example.test@other.example.test/pay",
        "https://",
        "http://[bad",
        "https://example.test:port/",
    ):
        assert "<a " not in linked(words) and "<script" not in linked(words), words
    assert linked('https://example.test/"onmouseover="x') == (
        outside.format("https://example.test/") + "&quot;onmouseover=&quot;x"
    )
    send(cast, "owner_a", "SYNTHETIC δείτε https://example.test/odigies και <b>όχι</b> αυτό")
    conversation = html(cast, "admin", "messages/")
    assert outside.format("https://example.test/odigies") in conversation
    assert "&lt;b&gt;όχι&lt;/b&gt;" in conversation and "<b>όχι</b>" not in conversation


def test_a_draft_sent_finishes_its_task(cast):
    from apps.messaging.models import Task

    task, draft = drafted(cast)
    assert post(cast, "admin", f"office/drafts/{draft.id}/send/", {"version": 1}).status_code == 200
    with tenant_context(cast.A.id):
        assert Task.objects.get(id=task.id).status == "answered"


def test_a_task_its_draft_answers_is_finished_now_for_the_recent_list(cast):
    """The answered task kept its old time and fell below the 30 most recently finished."""
    from apps.messaging.models import Task

    task, draft = drafted(cast)
    with tenant_context(cast.A.id):
        Task.objects.filter(id=task.id).update(updated_at=timezone.now() - timedelta(days=10))
    assert post(cast, "admin", f"office/drafts/{draft.id}/send/", {"version": 1}).status_code == 200
    with tenant_context(cast.A.id):
        assert Task.objects.get(id=task.id).updated_at > timezone.now() - timedelta(minutes=5)


def test_the_counts_are_read_by_their_own_person_only_and_only_while_they_handle_the_client(cast):
    from apps.businesses.models import Membership, OfficeDigest
    from core.digest import refresh
    from core.tenancy import identity_context

    for business in (cast.A, cast.B):
        with tenant_context(business.id):
            refresh()
    with identity_context(cast.clerk.pk):
        assert list(OfficeDigest.unscoped.values_list("person_id", "business_id")) == [
            (cast.clerk.pk, cast.A.id)
        ]
    with tenant_context(cast.A.id):  # the membership ends without a count: the database still hides the row
        Membership.objects.filter(person=cast.clerk).update(active=False)
        assert OfficeDigest.objects.filter(person=cast.clerk).exists()
    with identity_context(cast.clerk.pk):
        assert not OfficeDigest.unscoped.exists()
    with tenant_context(cast.A.id):
        refresh()  # and the next count drops it
        assert not OfficeDigest.objects.filter(person=cast.clerk).exists()


def test_outside_a_client_a_person_reads_only_their_own_notices(cast):
    from core.tenancy import identity_context

    send(cast, "owner_a", "SYNTHETIC question for the office")
    with tenant_context(cast.A.id):
        assert Notification.objects.exclude(recipient=cast.clerk).exists()  # others have notices here
    with identity_context(cast.clerk.pk):
        assert not Notification.unscoped.exclude(recipient=cast.clerk).exists()
    with tenant_context(
        cast.B.id, cast.clerk.pk
    ):  # inside a client's space, that client's rows only, as before
        assert not Notification.unscoped.exclude(business_id=cast.B.id).exists()


def test_clients_who_need_something_come_first(cast):
    calm, busy = more_clients(cast, ["SYNTHETIC Aardvark", "SYNTHETIC Zulu"])
    with tenant_context(busy.id):
        Obligation.objects.create(title="SYNTHETIC late", due_at=timezone.now() - timedelta(days=1))
        from core.digest import refresh

        refresh()
    page = cast.client("admin").get("/office/").content.decode()
    assert page.index(f'href="/b/{busy.id}/office/"') < page.index(f'href="/b/{calm.id}/office/"')


def test_one_request_sends_to_one_group_of_clients_at_most(cast):
    from apps.messaging.models import Message
    from core.office import COMPOSE_GROUP

    chosen = [
        str(b.id) for b in more_clients(cast, [f"SYNTHETIC Group {i:02d}" for i in range(COMPOSE_GROUP)])
    ]
    response = cast.client("admin").post(
        "/office/send/",
        {"kind": "message", "body": "SYNTHETIC to many", "clients": chosen + [str(cast.A.id)]},
        content_type="application/json",
        headers=JSON,
    )
    assert response.status_code == 413 and response.json()["error"] == "too_many_clients"
    with tenant_context(cast.A.id):
        assert not Message.objects.filter(direction="out").exists()
    page = cast.client("admin").get("/office/send/").content.decode()
    assert f'data-group="{COMPOSE_GROUP}"' in page  # the page sends a longer list in groups of this many


def test_the_sweep_counts_a_client_again_once_its_numbers_are_five_minutes_old(cast):
    from apps.businesses.models import OfficeDigest
    from core.digest import EVERY, due, refresh

    with tenant_context(cast.A.id):
        refresh()
        assert not due()
        Obligation.objects.create(title="SYNTHETIC late", due_at=timezone.now() - timedelta(minutes=1))
        OfficeDigest.objects.update(counted_at=timezone.now() - EVERY - timedelta(seconds=1))
        assert due()
    late = office_row(cast, "admin", cast.A)["deadlines"]["late"]
    import io
    from django.core.management import call_command

    call_command("sweep", business=[str(cast.A.id)], stdout=io.StringIO(), stderr=io.StringIO())
    assert office_row(cast, "admin", cast.A)["deadlines"]["late"] == late + 1


def test_an_invitation_email_handed_to_the_mail_server_reads_unknown_until_its_outcome_is_recorded(
    cast, monkeypatch
):
    """A restart after the server took the email left «Χωρίς email» on a link already in the inbox."""
    from apps.notifications import channels

    seen = []

    def sending(address, subject, body, key):
        seen.append(
            Invitation.objects.filter(person__email=address).values_list("email_status", flat=True).first()
        )
        return channels.DeliveryResult("sent", "SYNTHETIC-id")

    monkeypatch.setattr(channels, "send_mail", sending)
    response = cast.client("admin").post(
        "/office/clients/",
        {"name": "SYNTHETIC Epsilon", "afm": "094000085", "owner_email": world.unique_email("owner")},
        headers=JSON,
    )
    assert response.status_code == 201, response.content
    assert (
        seen == ["unknown"]
        and Invitation.objects.get(id=response.json()["invitation_id"]).email_status == "sent"
    )


def test_inbox_departed_owner_and_messages_right_on_task_actions(cast):
    """A task whose owner left staff shows an explicit placeholder instead of silently
    selecting the first staff member, and task_assign / internal_note require the messages right."""
    from apps.businesses.models import FirmStaff, Membership
    from apps.messaging.models import Task

    task, _draft = drafted(cast)
    # Assign to clerk first, then deactivate clerk on firm staff.
    with tenant_context(cast.A.id):
        Task.objects.filter(id=task.id).update(owner=cast.clerk, status="assigned")
    # Clerk without messages right cannot assign tasks or add internal notes.
    with tenant_context(cast.A.id):
        Membership.objects.filter(person=cast.clerk).update(rights=["documents"])
    assert post(
        cast,
        "clerk",
        f"office/tasks/{task.id}/assign/",
        {"owner": cast.admin.pk, "status": "in_progress", "seen": f"assigned:{cast.clerk.pk}"},
    ).status_code in (403, 404)
    assert post(
        cast, "clerk", f"office/messages/{task.message_id}/note/", {"body": "SYNTHETIC"}
    ).status_code in (
        403,
        404,
    )
    # Deactivate clerk from firm staff: inbox renders the departed-owner placeholder selected.
    FirmStaff.objects.filter(person=cast.clerk).update(active=False)
    inbox = html(cast, "admin", "office/inbox/")
    assert '<option value="" disabled selected>Πρώην υπεύθυνος — επιλέξτε νέο</option>' in inbox


def test_linked_filter_trims_typographic_punctuation_and_normalizes_default_port(settings):
    """Typographic quotes, apostrophes, dashes and hidden chars do not join the URL, and
    the app's own origin with explicit :443 opens in place while plain http stays external (matching Policy.cs)."""
    from core.templatetags.labels import linked

    settings.PUBLIC_ORIGIN = "https://one.example.test"
    outside = '<a href="{0}" target="_blank" rel="noopener noreferrer">{0}</a>'
    assert linked("“https://example.test/a”") == "“" + outside.format("https://example.test/a") + "”"
    assert linked("‘https://example.test/b’—δείτε") == (
        "‘" + outside.format("https://example.test/b") + "’—δείτε"
    )
    assert linked("https://example.test/c—αυτό") == outside.format("https://example.test/c") + "—αυτό"
    assert linked("https://example.test/d\ufeffextra") == (
        outside.format("https://example.test/d") + "\ufeffextra"
    )
    assert linked("https://one.example.test:443/b/1/documents/") == (
        '<a href="https://one.example.test:443/b/1/documents/">https://one.example.test:443/b/1/documents/</a>'
    )
    assert linked("http://one.example.test/b/1/documents/") == outside.format(
        "http://one.example.test/b/1/documents/"
    )


def test_visible_approvals_limit_stops_early_and_obligation_form_dedupes_retries(cast, monkeypatch):
    """Visible_approvals(limit=4) stops after 4 visible items without probing older files,
    and retrying the office deadline/payment form with the same client_reference creates one obligation."""
    from apps.approvals import services as approval_services
    from apps.approvals.models import Approval
    from apps.documents.models import Document
    from apps.obligations.models import Obligation

    with tenant_context(cast.A.id):
        for i in range(8):
            doc = Document.objects.create(
                name=f"doc-{i}.pdf",
                mime="application/pdf",
                size=10,
                sha256=f"{i:064x}",
                storage_key=f"test/{cast.A.id}/x10-{i}",
                source="office",
                published=True,
                scan_state="clean",
            )
            Approval.objects.create(
                kind="office_prepared",
                title=f"SYNTHETIC approval {i}",
                requested_by=cast.admin,
                approver=cast.owner_a,
                document=doc,
                decision="approved",
                decided_at=timezone.now(),
            )
        checked = []
        orig_reachable = approval_services.reachable

        def spy(item, person=None):
            checked.append(item.id)
            return orig_reachable(item, person)

        monkeypatch.setattr(approval_services, "reachable", spy)
        got = approval_services.visible_approvals(
            cast.admin, Approval.objects.exclude(decision="pending"), limit=4
        )
        assert len(got) == 4 and len(checked) == 4

    # Office deadline & payment forms include {% send_code %} and dedupe retries with the same client_reference.
    page = html(cast, "admin", "office/dates/") + html(cast, "admin", "office/asked/")
    assert page.count('name="client_reference"') >= 3  # payment, deadline, document request
    future = (timezone.localdate() + timedelta(days=10)).isoformat()
    payload = {
        "client_reference": "11111111-2222-3333-4444-555555555555",
        "title": "SYNTHETIC retry deadline",
        "action_text": "SYNTHETIC send invoices",
        "due_date": future,
    }
    first = post(cast, "admin", "office/obligations/create/", payload)
    second = post(cast, "admin", "office/obligations/create/", payload)
    assert first.status_code == 201 and second.status_code == 200
    assert first.json()["id"] == second.json()["id"]
    with tenant_context(cast.A.id):
        assert Obligation.objects.filter(title="SYNTHETIC retry deadline").count() == 1


def test_a_draft_whose_asker_can_no_longer_read_its_answer_stays_for_review_with_the_reason(cast):
    """Whoever asked lost the messages right; «Αποστολή» of the draft said «Δεν βρέθηκε.»
    and nothing more. Now the reason, and the draft is still there to use another way."""
    from apps.messaging.models import DraftReply, Message
    from tests.support.acts import set_rights

    task, draft = drafted(cast)
    with tenant_context(cast.A.id):
        rights = set(Membership.objects.get(id=cast.members[("owner_a", "A")].id).rights)
    set_rights(cast, "owner_a", rights - {"messages"})
    refused = post(cast, "admin", f"office/drafts/{draft.id}/send/", {"version": 1})
    assert (refused.status_code, refused.json()["error"]) == (409, "recipient_cannot_read")
    assert "«μηνύματα»" in refused.json()["message"]
    with tenant_context(cast.A.id):
        assert DraftReply.objects.get(id=draft.id).status == "review"
        assert not Message.objects.filter(direction="out").exists()
    set_rights(cast, "owner_a", rights)
    assert post(cast, "admin", f"office/drafts/{draft.id}/send/", {"version": 1}).status_code == 200
