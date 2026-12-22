"""OFFICEAPI: the office's API for its own automations and agent (core/office_api.py, apps/businesses/assistant.py).
A key acts as the firm's assistant, inside each client's space, by the rules of that client's pages. Synthetic data."""

import hashlib
import json
from datetime import timedelta
from decimal import Decimal
import pytest
from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.utils import timezone
from apps.accounts.models import Device, Invitation
from apps.accounts.services import extra_device_invitation, issue_invitation
from apps.audit.models import AuditEvent
from apps.businesses.assistant import ASSISTANT_NAME, SCOPES, issue_key, still_live
from apps.businesses.models import FirmEvent, FirmStaff, Membership, OfficeKey
from apps.businesses.services import (
    add_staff,
    deactivate_staff,
    provision_business,
    reinstate_staff,
    unassign_staff,
)
from apps.messaging.models import Message
from apps.messaging.services import visible_messages
from apps.notifications.models import Notification
from apps.notifications.services import notify
from apps.numbers.models import MonthFigures
from apps.obligations.models import Obligation
from apps.publishing.models import Submission
from core.errors import DomainError
from core.office import COMPOSED_NOTICE
from core.tenancy import tenant_context
from tests.support.acts import flags, send
from tests.support.ceremony import JSON
from tests.support.content import pdf, report
from tests.support.world import AFM, ALL, NO_PAYROLL, random_ip, unique_email

EVERY = sorted(SCOPES)
RF = "RF18 5390 0754 7034"  # synthetic, with a valid ISO 11649 check


def key(cast, scopes=EVERY, networks=""):
    """A key the office's administrator made, and its secret. 30 days: one that reads the clients' content and may be
    used from anywhere lasts no longer (KEY-07, tests/rules/test_office_keys.py)."""
    item, secret, _given = issue_key(
        cast.admin, cast.devices["admin"], "SYNTHETIC automation", scopes, 30, networks
    )
    return item, secret


def give_payroll(cast):
    """The assistant with every right at A, as an administrator gives it on the client's page: a new one has no
    payroll (core/policy.py staff_rights)."""
    with tenant_context(cast.A.id):
        Membership.objects.filter(person=assistant(cast).person).update(rights=ALL)


def api(secret, ip=None):
    return Client(REMOTE_ADDR=ip or random_ip(), HTTP_AUTHORIZATION="Bearer " + secret)


def batch(secret, path, items):
    return api(secret).post(f"/api/office/{path}/", {"items": items}, content_type="application/json")


def assistant(cast):
    return FirmStaff.objects.select_related("person").get(firm=cast.firm, person__agent=True)


def due(days=20):
    return (timezone.localdate() + timedelta(days=days)).isoformat()


def last_month():
    return (timezone.localdate().replace(day=1) - timedelta(days=1)).strftime("%Y-%m")


# OFFICEAPI-01: a key is made in «Ρυθμίσεις γραφείου», shown once, and brings the assistant -------------------------


def test_a_key_made_in_the_settings_brings_the_assistant_with_every_client(cast):
    admin = cast.client("admin")
    made = admin.post(
        "/office/keys/",
        {"name": "SYNTHETIC myDATA", "scopes": EVERY, "days": "30"},
        content_type="application/json",
        headers=JSON,
    )
    assert made.status_code == 201, made.content
    secret = made.json()["secret"]
    assert secret.startswith("tmk_") and "2 πελάτες" in made.json()["message"]
    item = OfficeKey.objects.get(id=made.json()["key_id"])
    assert item.scopes == EVERY and not OfficeKey.objects.filter(token_hash=secret).exists()  # only its hash
    staff = assistant(cast)
    assert staff.role == "staff" and staff.active and staff.person.first_name == ASSISTANT_NAME
    assert not staff.person.has_usable_password() and not Device.objects.filter(person=staff.person).exists()
    for business in (cast.A, cast.B):
        with tenant_context(business.id):
            member = Membership.objects.get(person=staff.person)
            assert member.role == "staff" and member.rights == NO_PAYROLL and member.active
            assert not Invitation.objects.filter(person=staff.person).exists()
    assert mail.outbox == []  # nobody was sent a link
    assert FirmEvent.objects.filter(firm=cast.firm, action="office_key.issued", subject=str(item.id)).exists()
    second = admin.post(
        "/office/keys/",
        {"name": "SYNTHETIC agent", "scopes": ["clients:read"], "days": 30},
        content_type="application/json",
        headers=JSON,
    )
    assert (
        second.status_code == 201
        and FirmStaff.objects.filter(firm=cast.firm, person__agent=True).count() == 1
    )
    page = admin.get("/office/settings/").content.decode()
    assert "SYNTHETIC myDATA" in page and "SYNTHETIC agent" in page and secret not in page
    staff_page = admin.get("/office/staff/").content.decode()
    assert ASSISTANT_NAME in staff_page and "@agent.invalid" not in staff_page


def test_only_an_administrator_makes_or_revokes_a_key_of_their_own_office(cast):
    item, secret = key(cast)
    clerk = cast.client("clerk")
    asked = clerk.post(
        "/office/keys/", {"name": "SYNTHETIC", "scopes": EVERY}, content_type="application/json", headers=JSON
    )
    assert asked.status_code == 403
    assert (
        clerk.post(
            f"/office/keys/{item.id}/revoke/", {}, content_type="application/json", headers=JSON
        ).status_code
        == 403
    )
    assert "Κλειδιά για αυτοματισμούς" not in clerk.get("/office/settings/").content.decode()
    other = cast.client("admin2").post(
        f"/office/keys/{item.id}/revoke/", {}, content_type="application/json", headers=JSON
    )
    assert other.status_code == 404
    assert api(secret).get("/api/office/").status_code == 200
    revoked = cast.client("admin").post(
        f"/office/keys/{item.id}/revoke/", {}, content_type="application/json", headers=JSON
    )
    assert revoked.status_code == 200 and api(secret).get("/api/office/").status_code == 401
    assert FirmEvent.objects.filter(
        firm=cast.firm, action="office_key.revoked", subject=str(item.id)
    ).exists()


@pytest.mark.parametrize(
    "fields,code",
    [
        ({"name": "", "scopes": EVERY}, "key_name_required"),
        ({"name": "SYNTHETIC", "scopes": []}, "invalid_scopes"),
        ({"name": "SYNTHETIC", "scopes": ["clients:read", "people:write"]}, "invalid_scopes"),
        ({"name": "SYNTHETIC", "scopes": EVERY, "days": "1000"}, "invalid_lifetime"),
        (
            {"name": "SYNTHETIC", "scopes": EVERY, "networks": "10.0.0.0/8, not-an-address"},
            "invalid_networks",
        ),
    ],
)
def test_a_key_is_made_only_as_the_form_allows(cast, fields, code):
    answer = cast.client("admin").post("/office/keys/", fields, content_type="application/json", headers=JSON)
    assert answer.status_code == 400 and answer.json()["error"] == code
    assert not OfficeKey.objects.filter(firm=cast.firm).exists()
    assert not FirmStaff.objects.filter(firm=cast.firm, person__agent=True).exists()


# OFFICEAPI-02: a key answers only while it is live, for what it allows, from where it allows -------------------------


def test_a_key_answers_only_while_it_is_live_and_only_for_what_it_allows(cast):
    item, secret = key(cast, ["clients:read"])
    assert api(secret).get("/api/office/").json()["scopes"] == ["clients:read"]
    assert api(secret).get("/api/office/clients/").status_code == 200
    refused = batch(secret, "messages", [{"afm": AFM["A"], "key": "m-1", "body": "SYNTHETIC"}])
    assert refused.status_code == 403 and refused.json()["error"] == "office_key_scope"
    assert Client(REMOTE_ADDR=random_ip()).get("/api/office/clients/").status_code == 401
    assert api("tmk_" + "x" * 43).get("/api/office/clients/").status_code == 401
    assert (
        cast.client("admin").get("/api/office/clients/").status_code == 401
    )  # a signed-in browser is no key
    FirmStaff.objects.filter(firm=cast.firm, person__agent=True).update(active=False)
    assert (
        api(secret).get("/api/office/clients/").status_code == 401
    )  # a deactivated assistant stops every key
    FirmStaff.objects.filter(firm=cast.firm, person__agent=True).update(active=True)
    OfficeKey.objects.filter(id=item.id).update(expires_at=timezone.now() - timedelta(seconds=1))
    assert api(secret).get("/api/office/clients/").status_code == 401


def test_a_key_with_addresses_answers_only_from_them(cast):
    _item, secret = key(cast, ["clients:read"], "10.250.0.0/16")
    assert api(secret, ip="10.250.3.4").get("/api/office/clients/").status_code == 200
    away = api(secret, ip="10.9.3.4").get("/api/office/clients/")
    assert away.status_code == 403 and away.json()["error"] == "office_key_network"


def test_wrong_keys_from_one_address_are_slowed_down(cast):
    ip = random_ip()
    for _ in range(30):
        assert api("tmk_wrong", ip).get("/api/office/").status_code == 401
    assert api("tmk_wrong", ip).get("/api/office/").status_code == 429


def test_a_revocation_that_committed_meanwhile_wins_under_the_lock(cast):
    item, _secret = key(cast)
    seen = OfficeKey.objects.select_related("person").get(
        id=item.id
    )  # as the request read it before the lock
    OfficeKey.objects.filter(id=item.id).update(revoked_at=timezone.now())
    with pytest.raises(DomainError) as refused:
        still_live(seen)
    assert refused.value.code == "office_key_refused"


def test_a_key_revoked_while_its_clients_are_counted_gets_no_list(cast, monkeypatch):
    """The list of clients was counted after the key's check and sent whatever happened meanwhile; with up to
    500 clients that takes a while. A revocation that committed while they were counted wins."""
    import core.office

    item, secret = key(cast, ["clients:read"])
    counted = core.office.client_rows

    def revoked_meanwhile(*args, **kwargs):
        rows = counted(*args, **kwargs)
        OfficeKey.objects.filter(id=item.id).update(revoked_at=timezone.now())  # «Ανάκληση» in another tab
        return rows

    monkeypatch.setattr(core.office, "client_rows", revoked_meanwhile)
    refused = api(secret).get("/api/office/clients/")
    assert (refused.status_code, refused.json()["error"]) == (401, "office_key_refused")
    assert "clients" not in refused.json()


def test_an_assistant_removed_while_a_files_answer_is_written_gets_none(cast, monkeypatch):
    """The files were read and checked, then their names written out after the check; a removal from the
    client that committed meanwhile let them leave."""
    import apps.documents.services as documents

    _item, secret = key(cast, ["content:read"])
    report(cast.A)
    named = documents.display_name

    def removed_meanwhile(document):
        with tenant_context(cast.A.id):  # «Αφαίρεση» in another tab
            assert Membership.objects.filter(person=assistant(cast).person).update(active=False) == 1
        return named(document)

    monkeypatch.setattr(documents, "display_name", removed_meanwhile)
    refused = api(secret).get(f"/api/office/clients/{AFM['A']}/files/")
    assert refused.status_code in (403, 404) and "files" not in refused.json()


# OFFICEAPI-03: the clients by ΑΦΜ, and what waits at each -----------------------------------------------------------


def test_the_list_is_the_clients_the_assistant_handles(cast):
    _item, secret = key(cast)
    listed = api(secret).get("/api/office/clients/").json()["clients"]
    assert [row["afm"] for row in listed] == [AFM["A"], AFM["B"]]
    assert set(listed[0]) == {
        "afm",
        "name",
        "attention",
        "alerts",
        "tasks",
        "publications",
        "deadlines",
        "requests",
        "people",
        "security_changes",
        "unopened",
    }
    assert api(secret).get(f"/api/office/clients/{AFM['C']}/").status_code == 404  # another office's client
    assert api(secret).get("/api/office/clients/12345/").status_code == 400
    unassign_staff(cast.admin, assistant(cast).id, cast.B.id, cast.devices["admin"])
    assert [row["afm"] for row in api(secret).get("/api/office/clients/").json()["clients"]] == [AFM["A"]]
    assert api(secret).get(f"/api/office/clients/{AFM['B']}/").status_code == 404


def test_what_waits_at_a_client_names_the_work_and_not_what_the_client_wrote(cast):
    _item, secret = key(cast)
    send(cast, "owner_a", "SYNTHETIC private question")
    batch(
        secret,
        "obligations",
        [
            {
                "afm": AFM["A"],
                "key": "vat-10",
                "title": "SYNTHETIC ΦΠΑ",
                "action_text": "SYNTHETIC",
                "due_date": due(),
            }
        ],
    )
    shown = api(secret).get(f"/api/office/clients/{AFM['A']}/").json()
    assert shown["task_count"] == 1 and shown["tasks"][0]["title"] == "Μήνυμα πελάτη"
    assert [row["key"] for row in shown["deadlines"]] == ["vat-10"] and shown["attention"]
    assert "SYNTHETIC private question" not in json.dumps(shown, ensure_ascii=False)
    listed = api(secret).get("/api/office/clients/").json()["clients"][0]
    assert listed["tasks"] == 1 and listed["deadlines"]["soon"] == 0


# OFFICEAPI-04: numbers, deadlines, payments and messages to many clients, each once ----------------------------------


def test_numbers_for_many_clients_in_one_call(cast):
    item, secret = key(cast, ["numbers:write"])
    month = last_month()
    answer = batch(
        secret,
        "figures",
        [
            {"afm": AFM["A"], "months": [{"month": month, "income": "1000.00", "expenses": "400.00"}]},
            {"afm": AFM["B"], "months": [{"month": month, "income": "50", "expenses": "20"}]},
            {"afm": AFM["C"], "months": [{"month": month, "income": "1", "expenses": "1"}]},
        ],
    )
    assert answer.status_code == 207
    results = answer.json()["results"]
    assert [row["ok"] for row in results] == [True, True, False] and results[2]["error"] == "client_not_found"
    assert results[0]["months"] == [{"month": month, "status": "saved", "final": False}]
    with tenant_context(cast.A.id):
        assert MonthFigures.objects.get(month=month).source == "mydata"
        saved = AuditEvent.objects.filter(event="figures.saved").latest("sequence")
        assert saved.actor.agent and saved.metadata["office_key_id"] == str(item.id)
    again = batch(
        secret,
        "figures",
        [{"afm": AFM["A"], "months": [{"month": month, "income": "1000.00", "expenses": "400.00"}]}],
    )
    assert again.status_code == 200 and again.json()["results"][0]["months"][0]["status"] == "unchanged"
    future = (timezone.localdate() + timedelta(days=40)).strftime("%Y-%m")
    mixed = batch(
        secret,
        "figures",
        [
            {
                "afm": AFM["B"],
                "months": [
                    {"month": month, "income": "70", "expenses": "20"},
                    {"month": future, "income": "1", "expenses": "1"},
                ],
            }
        ],
    )
    refused = mixed.json()["results"][0]
    assert refused["error"] == "future_month" and future in refused["message"]
    with tenant_context(cast.B.id):
        assert MonthFigures.objects.get(month=month).income == Decimal("50")  # nothing of that client changed


def test_many_clients_set_to_quarters_or_months_in_one_call(cast):
    """«Νούμερα ανά» for many clients at once, through the assistant: each client set as on its
    page, and figures/ then takes only that kind of period from it."""
    item, secret = key(cast, ["clients:read", "numbers:write"])
    answer = batch(
        secret,
        "figures/period",
        [
            {"afm": AFM["A"], "figures_period": "quarter"},
            {"afm": AFM["B"], "figures_period": "quarter"},
            {"afm": AFM["C"], "figures_period": "quarter"},
            {"afm": AFM["B"], "figures_period": "year"},
        ],
    )
    assert answer.status_code == 207 and answer.json()["done"] == 2
    results = answer.json()["results"]
    assert [row.get("error") for row in results] == [None, None, "client_not_found", "invalid_figures_period"]
    assert results[0] == {"afm": AFM["A"], "ok": True, "figures_period": "quarter", "changed": True}
    with tenant_context(cast.A.id):
        saved = AuditEvent.objects.get(event="settings.figures_period")
        assert saved.actor.agent and saved.metadata["office_key_id"] == str(item.id)
    assert api(secret).get(f"/api/office/clients/{AFM['A']}/").json()["figures_period"] == "quarter"
    again = batch(secret, "figures/period", [{"afm": AFM["A"], "figures_period": "quarter"}])
    assert again.status_code == 200 and again.json()["results"][0]["changed"] is False
    with tenant_context(cast.A.id):
        assert (
            AuditEvent.objects.filter(event="settings.figures_period").count() == 1
        )  # nothing changed, nothing kept
    months = batch(
        secret, "figures", [{"afm": AFM["A"], "months": [{"month": last_month(), "expenses": "400.00"}]}]
    )
    assert months.json()["results"][0]["error"] == "figures_by_quarter"
    back = batch(secret, "figures/period", [{"afm": AFM["B"], "figures_period": "month"}])
    assert back.json()["results"][0]["changed"] is True
    _other, reader = key(cast, ["clients:read"])
    refused = batch(reader, "figures/period", [{"afm": AFM["A"], "figures_period": "month"}])
    assert refused.status_code == 403 and refused.json()["error"] == "office_key_scope"


def test_deadlines_and_payments_once_each_by_their_key_and_by_the_assistants_rights(cast):
    _item, secret = key(cast, ["obligations:write"])
    items = [
        {
            "afm": AFM["A"],
            "key": "vat-10",
            "title": "SYNTHETIC ΦΠΑ",
            "action_text": "SYNTHETIC",
            "due_date": due(),
        },
        {
            "afm": AFM["A"],
            "key": "efka-10",
            "category": "efka",
            "amount": "120.50",
            "code": RF,
            "due_date": due(),
        },
    ]
    held = batch(
        secret, "obligations", items[1:]
    )  # an ΕΦΚΑ payment tells the payroll, which nobody gave it yet
    assert held.json()["results"][0]["error"] == "payroll_right_required"
    give_payroll(cast)
    first = batch(secret, "obligations", items)
    assert first.status_code == 200 and [row["created"] for row in first.json()["results"]] == [True, True]
    again = batch(secret, "obligations", items)
    assert [row["created"] for row in again.json()["results"]] == [False, False]
    assert [row["id"] for row in again.json()["results"]] == [row["id"] for row in first.json()["results"]]
    with tenant_context(cast.A.id):
        assert Obligation.objects.count() == 2
        assert Notification.objects.filter(
            recipient=cast.owner_a, event_key__startswith="obligation-created:"
        ).exists()
        Membership.objects.filter(person=assistant(cast).person).update(rights=NO_PAYROLL)
    refused = batch(
        secret,
        "obligations",
        [
            {
                "afm": AFM["A"],
                "key": "fmy-10",
                "category": "fmy",
                "amount": "80",
                "code": RF,
                "due_date": due(),
            }
        ],
    )
    assert refused.json()["results"][0]["error"] == "payroll_right_required"


def test_a_second_payment_under_a_used_key_is_refused_never_answered_as_the_first(cast):
    """Two payments of one client under one key answered "done 2 of 2" with one id,
    and one payment was saved. The key names one thing: the second is refused, and the same batch again answers the
    same."""
    _item, secret = key(cast, ["obligations:write"])
    one = {"afm": AFM["A"], "key": "vat-10", "category": "vat", "code": RF, "due_date": due()}
    answer = batch(secret, "obligations", [{**one, "amount": "120.00"}, {**one, "amount": "780.00"}])
    assert answer.status_code == 207 and answer.json()["done"] == 1, answer.content
    first, second = answer.json()["results"]
    assert first["created"] and second["error"] == "key_reused" and "id" not in second
    with tenant_context(cast.A.id):
        assert Obligation.objects.count() == 1
    for changed in (
        {"due_date": due(21)},
        {"code": "1234567890"},
        {"category": "enfia"},
        {"title": "SYNTHETIC"},
    ):
        refused = batch(secret, "obligations", [{**one, "amount": "120.00", **changed}])
        assert refused.json()["results"][0]["error"] == "key_reused", changed
    # Two payments under their own keys are two payments, and the batch sent again answers the same two.
    own = [{**one, "amount": "120,00"}, {**one, "key": "vat-10-b", "amount": "780.00"}]
    sent, again = batch(secret, "obligations", own), batch(secret, "obligations", own)
    assert [row["created"] for row in sent.json()["results"]] == [False, True]
    assert [row["created"] for row in again.json()["results"]] == [False, False]
    assert [row["id"] for row in again.json()["results"]] == [row["id"] for row in sent.json()["results"]]
    assert sent.json()["results"][0]["id"] == first["id"]
    with tenant_context(cast.A.id):
        assert Obligation.objects.count() == 2


def test_deadline_replay_rejects_changed_instructions_or_reminders_but_survives_reopen(cast):
    """Reusing a key with different instructions or reminder days was accepted as a replay.
    Changed instructions or reminders must be refused with key_reused, while a genuine retry after reopening still
    works."""
    from apps.obligations.services import act, instructions

    _item, secret = key(cast, ["obligations:write"])
    base = {
        "afm": AFM["A"],
        "key": "docs-oct",
        "title": "Τιμολόγια Οκτωβρίου",
        "action_text": "Sales invoices",
        "due_date": due(),
        "reminders": [7],
    }
    first = batch(secret, "obligations", [base]).json()["results"][0]
    assert first["ok"] and first["created"]
    # Identical retry returns the same id.
    replay = batch(secret, "obligations", [base]).json()["results"][0]
    assert replay["ok"] and not replay["created"] and replay["id"] == first["id"]
    # Changed instructions or reminder choices are refused with key_reused.
    for changed in (
        {"action_text": "Purchase invoices"},
        {"reminders": [1]},
        {"reminders": []},
    ):
        refused = batch(secret, "obligations", [{**base, **changed}]).json()["results"][0]
        assert not refused["ok"] and refused["error"] == "key_reused", changed
    omitted = {k: v for k, v in base.items() if k != "reminders"}
    refused_omitted = batch(secret, "obligations", [omitted]).json()["results"][0]
    assert not refused_omitted["ok"] and refused_omitted["error"] == "key_reused"
    with tenant_context(cast.A.id):
        row = Obligation.objects.get(id=first["id"])
        assert instructions(row) == "Sales invoices" and row.reminder_days == [7]
        # Reopen appends a note under the instructions: a genuine retry of the original request must still succeed.
        act(cast.admin, row.id, "reopen", note="Missing credit notes", revision=row.revision)
    after_reopen = batch(secret, "obligations", [base]).json()["results"][0]
    assert after_reopen["ok"] and not after_reopen["created"] and after_reopen["id"] == first["id"]
    # Changed instructions after reopening are still refused.
    changed_after = batch(secret, "obligations", [{**base, "action_text": "Purchase invoices"}]).json()[
        "results"
    ][0]
    assert not changed_after["ok"] and changed_after["error"] == "key_reused"
    # Legacy fallback (rows without action_hash in AuditEvent) still allows legitimate replay after reopening.
    base_default = {
        "afm": AFM["A"],
        "key": "docs-legacy",
        "title": "Παραστατικά",
        "action_text": "Bank statements",
        "due_date": due(),
    }
    legacy = batch(secret, "obligations", [base_default]).json()["results"][0]
    assert legacy["ok"] and legacy["created"]
    with tenant_context(cast.A.id):
        row = Obligation.objects.get(id=legacy["id"])
        act(cast.admin, row.id, "reopen", note="Need page 2", revision=row.revision)
    assert batch(secret, "obligations", [base_default]).json()["results"][0]["id"] == legacy["id"]
    assert (
        batch(secret, "obligations", [{**base_default, "action_text": "Other"}]).json()["results"][0]["error"]
        == "key_reused"
    )
    # A pre-upgrade legacy deadline created with omitted reminders (no explicit_reminders key in audit
    # metadata) must still replay cleanly after the office changes Firm.reminder_days, preserving its stored schedule.
    from apps.audit.services import lock_audit_chain, record
    from apps.businesses.models import Firm
    from apps.obligations.services import due_from
    from core.runtime import encrypt_text

    due_iso = due(20)
    with tenant_context(cast.A.id):
        lock_audit_chain()
        legacy_row = Obligation(
            title="Παλιά προθεσμία",
            due_at=due_from({"due_date": due_iso}),
            external_key="docs-pre-upgrade",
            reminder_days=[14, 7, 2],
        )
        legacy_row.business_id = cast.A.id
        legacy_row.action_text_enc = encrypt_text(
            "Legacy instructions", "obligation", cast.A.id, legacy_row.id
        )
        legacy_row.save()
        record("obligation.created", legacy_row.id, None, {"key": "docs-pre-upgrade"}, "service")
    Firm.objects.filter(id=cast.firm.id).update(reminder_days=[5])
    legacy_payload = {
        "afm": AFM["A"],
        "key": "docs-pre-upgrade",
        "title": "Παλιά προθεσμία",
        "action_text": "Legacy instructions",
        "due_date": due_iso,
    }
    legacy_replay = batch(secret, "obligations", [legacy_payload]).json()["results"][0]
    assert legacy_replay["ok"] and not legacy_replay["created"] and legacy_replay["id"] == str(legacy_row.id)
    with tenant_context(cast.A.id):
        assert Obligation.objects.get(id=legacy_row.id).reminder_days == [14, 7, 2]
    # Explicit mismatched reminder days on that same legacy key are still rejected.
    legacy_mismatch = batch(secret, "obligations", [{**legacy_payload, "reminders": [5]}]).json()["results"][
        0
    ]
    assert not legacy_mismatch["ok"] and legacy_mismatch["error"] == "key_reused"


def test_retrying_a_one_time_office_key_with_the_same_send_code_never_creates_a_second_key(cast):
    """After a lost response on /office/keys/, retrying the same form submission created a
    second active key in PostgreSQL. Reusing the same client_reference must return 409 and keep one active key."""
    import uuid

    ref = str(uuid.uuid4())
    payload = {"name": "SYNTHETIC lost response", "scopes": EVERY, "days": 30, "client_reference": ref}
    first = cast.client("admin").post("/office/keys/", payload, content_type="application/json", headers=JSON)
    assert first.status_code == 201 and first.json().get("secret", "").startswith("tmk_"), first.content
    retry = cast.client("admin").post("/office/keys/", payload, content_type="application/json", headers=JSON)
    assert retry.status_code == 409 and retry.json()["error"] == "key_already_issued", retry.content
    assert OfficeKey.objects.filter(firm=cast.firm, revoked_at__isnull=True).count() == 1
    fresh = cast.client("admin").post(
        "/office/keys/",
        {**payload, "client_reference": str(uuid.uuid4())},
        content_type="application/json",
        headers=JSON,
    )
    assert (
        fresh.status_code == 201
        and OfficeKey.objects.filter(firm=cast.firm, revoked_at__isnull=True).count() == 2
    )


def test_an_impossible_or_past_deadline_is_refused_alone_and_the_rest_go_ahead(cast):
    """An item in the year 9999 answered the whole call 500, the items before it done and those after it
    never tried. It is refused alone now, as is one already past."""
    _item, secret = key(cast, ["obligations:write"])
    base = {"title": "SYNTHETIC", "action_text": "SYNTHETIC"}
    items = [
        {"afm": AFM["A"], "key": "d-1", "due_date": due(), **base},
        {"afm": AFM["A"], "key": "d-2", "due_at": "9999-12-31T23:59:00-12:00", **base},
        {"afm": AFM["A"], "key": "d-3", "due_date": "0001-01-01", **base},
        {"afm": AFM["A"], "key": "d-4", "due_date": due(-1), **base},
        {"afm": AFM["B"], "key": "d-5", "due_date": due(), **base},
    ]
    answer = batch(secret, "obligations", items)
    assert answer.status_code == 207 and answer.json()["done"] == 2, answer.content
    assert [row.get("error") for row in answer.json()["results"]] == [
        None,
        "invalid_due_date",
        "invalid_due_date",
        "due_in_past",
        None,
    ]
    with tenant_context(cast.A.id):
        assert list(Obligation.objects.values_list("external_key", flat=True)) == ["d-1"]
    with tenant_context(cast.B.id):
        assert list(Obligation.objects.values_list("external_key", flat=True)) == ["d-5"]


def test_messages_from_the_assistant_reach_each_client_once_and_say_they_are_automatic(cast):
    _item, secret = key(cast, ["messages:write"])
    items = [
        {"afm": AFM["A"], "key": "m-1", "body": "SYNTHETIC reminder"},
        {"afm": AFM["B"], "key": "m-1", "body": "SYNTHETIC reminder"},
    ]
    first = batch(secret, "messages", items)
    assert first.status_code == 200 and first.json()["done"] == 2
    assert [row["created"] for row in batch(secret, "messages", items).json()["results"]] == [False, False]
    with tenant_context(cast.A.id):
        message = Message.objects.get(client_reference="m-1")
        assert message.direction == "out" and message.released_at and message.sender.agent
        assert Notification.objects.filter(recipient=cast.owner_a, action_text=COMPOSED_NOTICE).exists()
        assert visible_messages(cast.owner_a)[-1]["author"] == "Το γραφείο · αυτόματο μήνυμα"
        assert visible_messages(cast.admin)[-1]["author"] == ASSISTANT_NAME
    changed = batch(secret, "messages", [{"afm": AFM["A"], "key": "m-1", "body": "SYNTHETIC other words"}])
    assert changed.json()["results"][0]["error"] == "message_idempotency_conflict"


def test_a_read_only_client_takes_nothing_and_the_others_go_ahead(cast):
    _item, secret = key(cast)
    flags(cast, "A", read_only=True)
    answer = batch(
        secret,
        "messages",
        [
            {"afm": AFM["A"], "key": "r-1", "body": "SYNTHETIC"},
            {"afm": AFM["B"], "key": "r-1", "body": "SYNTHETIC"},
        ],
    )
    results = answer.json()["results"]
    assert answer.status_code == 207 and [row["ok"] for row in results] == [False, True]
    assert results[0]["error"] == "read_only"
    assert api(secret).get(f"/api/office/clients/{AFM['A']}/").status_code == 200  # reading goes on


@pytest.mark.parametrize(
    "body,status,code",
    [
        ({"items": []}, 400, "items_required"),
        ({"items": "SYNTHETIC"}, 400, "items_required"),
        ({"items": [{"afm": AFM["A"]}, 3]}, 400, "items_required"),
        (
            {"items": [{"afm": AFM["A"], "key": f"m-{n}", "body": "SYNTHETIC"} for n in range(26)]},
            413,
            "too_many_items",
        ),
    ],
)
def test_a_call_carries_one_to_25_items(cast, body, status, code):
    _item, secret = key(cast)
    answer = api(secret).post("/api/office/messages/", body, content_type="application/json")
    assert answer.status_code == status and answer.json()["error"] == code
    with tenant_context(cast.A.id):
        assert not Message.objects.exists()


# OFFICEAPI-05: the clients' messages and files: read with content:read, recorded, nothing marked read ----------------


def test_reading_messages_and_files_is_recorded_and_marks_nothing_read(cast):
    item, secret = key(cast, ["content:read"])
    send(cast, "owner_a", "SYNTHETIC question for the office")
    shown = api(secret).get(f"/api/office/clients/{AFM['A']}/messages/").json()
    assert shown["messages"][0]["body"] == "SYNTHETIC question for the office"
    assert shown["messages"][0]["direction"] == "in" and shown["next"] is None
    assert shown["messages"][0]["sender_id"] == cast.owner_a.pk and shown["messages"][0]["reply_to"] is None
    assert "recipient_id" in shown["messages"][0]  # Whom it answered
    with tenant_context(cast.A.id):
        assert Message.objects.get(direction="in").read_by_office_at is None
        event = AuditEvent.objects.get(event="api.messages_read")
        assert event.actor.agent and event.metadata["office_key_id"] == str(item.id)
    version = report(cast.A)
    files = api(secret).get(f"/api/office/clients/{AFM['A']}/files/").json()["files"]
    assert [row["id"] for row in files] == [str(version.document_id)] and files[0]["shelf"] == "folder"
    got = api(secret).get(f"/api/office/clients/{AFM['A']}/files/{version.document_id}/")
    assert got.status_code == 200 and got["Content-Type"] == "application/octet-stream"
    assert b"synthetic report" in got.content and got["X-Techmerion-Sha256"] == version.document.sha256
    with tenant_context(cast.A.id):
        assert AuditEvent.objects.filter(
            event="document.download", object_id=str(version.document_id)
        ).exists()
    _other, listing_only = key(cast, ["clients:read"])
    assert api(listing_only).get(f"/api/office/clients/{AFM['A']}/messages/").status_code == 403
    assert api(listing_only).get(f"/api/office/clients/{AFM['A']}/files/").status_code == 403


def test_the_assistant_reads_only_what_its_rights_open(cast):
    _item, secret = key(cast, ["content:read"])
    payroll = report(cast.A, right="payroll", title="SYNTHETIC payroll")
    with tenant_context(cast.A.id):
        Membership.objects.filter(person=assistant(cast).person).update(rights=NO_PAYROLL)
    files = api(secret).get(f"/api/office/clients/{AFM['A']}/files/").json()["files"]
    assert str(payroll.document_id) not in [row["id"] for row in files]
    assert api(secret).get(f"/api/office/clients/{AFM['A']}/files/{payroll.document_id}/").status_code == 404


# OFFICEAPI-06: a file for a client, checked and published as the office's systems' files are ------------------------


def test_a_file_sent_by_key_waits_for_its_checks_and_is_sent_once(cast):
    _item, secret = key(cast, ["files:write"])
    raw = pdf(("AFM 094000001 period 2026-09",))
    meta = {
        "title": "SYNTHETIC ΦΠΑ Σεπτεμβρίου",
        "period": "2026-09",
        "sha256": hashlib.sha256(raw).hexdigest(),
        "key": "vat-2026-09",
    }

    def sent(afm=AFM["A"], fields=meta):
        return api(secret).post(
            f"/api/office/clients/{afm}/files/",
            {
                "file": SimpleUploadedFile("vat.pdf", raw, content_type="application/pdf"),
                "metadata": json.dumps(fields, ensure_ascii=False),
            },
        )

    first = sent()
    assert first.status_code == 201, first.content
    with tenant_context(cast.A.id):
        submission = Submission.objects.select_related("document").get(id=first.json()["id"])
        assert submission.auto_publish and submission.source == "api" and submission.expected_afm == AFM["A"]
        assert (
            submission.document.uploaded_by.agent and not submission.document.published
        )  # the checks come first
    again = sent()
    assert again.status_code == 200 and again.json()["id"] == first.json()["id"]
    assert sent(AFM["C"]).status_code == 404
    incomplete = sent(fields={**meta, "key": "vat-2026-09-b", "sha256": None})
    assert incomplete.status_code == 400 and incomplete.json()["error"] == "invalid_publication_metadata"


# OFFICEAPI-07: the assistant never signs in, never administers, and gets no notices ----------------------------------


def test_the_assistant_never_gets_a_link_a_device_the_admin_role_or_a_notice(cast):
    key(cast)
    staff = assistant(cast)
    with tenant_context(cast.A.id):
        with pytest.raises(DomainError) as refused:
            extra_device_invitation(cast.admin, staff.person.pk)
        assert refused.value.code == "assistant_never_signs_in"
        with pytest.raises(DomainError):
            issue_invitation(cast.admin, staff.person, "staff", ["messages"])
        assert notify(staff.person, "synthetic:1", "SYNTHETIC", cast.page(cast.A, "office/")) == []
    with pytest.raises(DomainError):
        add_staff(cast.admin, staff.person.email, "admin", cast.devices["admin"])
    deactivate_staff(cast.admin, staff.id, cast.devices["admin"])
    with pytest.raises(DomainError) as refused:
        reinstate_staff(cast.admin, staff.id, "admin", cast.devices["admin"])
    assert refused.value.code == "assistant_never_admin"
    assert reinstate_staff(cast.admin, staff.id, None, cast.devices["admin"]).role == "staff"
    business, _invitation, _token = provision_business(
        cast.admin, cast.devices["admin"], "SYNTHETIC Delta", "094000009", unique_email("owner")
    )
    with tenant_context(business.id):  # a new client is the assistant's too, with no link for it
        assert Membership.objects.filter(person=staff.person, active=True).exists()
        assert not Invitation.objects.filter(person=staff.person).exists()


def test_an_inactive_assistant_gets_no_new_key_until_it_is_back(cast):
    key(cast)
    deactivate_staff(cast.admin, assistant(cast).id, cast.devices["admin"])
    answer = cast.client("admin").post(
        "/office/keys/",
        {"name": "SYNTHETIC", "scopes": EVERY, "days": 30},
        content_type="application/json",
        headers=JSON,
    )
    assert answer.status_code == 409 and answer.json()["error"] == "assistant_inactive"
    assert OfficeKey.objects.filter(firm=cast.firm).count() == 1


def test_figures_sent_again_from_before_newer_ones_change_nothing(cast):
    """A retry of the 15th's figures, after the 16th's, put the older ones back; sent again without a date,
    the same figures moved their date to today."""
    from apps.numbers.models import MonthFigures

    secret = key(cast, ["clients:read", "numbers:write"])[1]
    month = last_month()

    def send(**fields):
        answer = batch(secret, "figures", [{"afm": AFM["A"], "months": [{"month": month, **fields}]}])
        return answer.json()["results"][0]["months"][0]["status"]

    assert send(income="2000.00", expenses="900.00", as_of=f"{month}-16") == "saved"
    assert send(income="1000.00", expenses="400.00", as_of=f"{month}-15") == "older"
    assert send(income="2000.00", expenses="900.00") == "unchanged"
    with tenant_context(cast.A.id):
        kept = MonthFigures.objects.get(month=month)
        assert (str(kept.income), kept.as_of.day) == ("2000.00", 16)


def test_a_period_given_twice_for_one_client_in_one_call_is_refused_before_either_is_written(cast):
    """One period of one client in two items of a call (55.000 and then 20.000) was written
    twice, each answered "saved", and the second amount stayed. Neither is written now, both are named, and the other
    clients of the call go ahead."""
    secret = key(cast, ["numbers:write"])[1]
    month = last_month()

    def entry(afm, income):
        return {"afm": afm, "months": [{"month": month, "income": income, "expenses": "400.00"}]}

    assert batch(secret, "figures", [entry(AFM["A"], "10000.00")]).status_code == 200
    answer = batch(
        secret,
        "figures",
        [entry(AFM["A"], "55000.00"), entry(AFM["B"], "70.00"), entry(AFM["A"], "20000.00")],
    )
    assert answer.status_code == 207 and answer.json()["done"] == 1
    first, other, second = answer.json()["results"]
    assert (first["ok"], other["ok"], second["ok"]) == (False, True, False)
    assert first["error"] == second["error"] == "duplicate_period"
    assert first["message"] == second["message"] and "στα στοιχεία 1, 3" in first["message"]
    with tenant_context(cast.A.id):
        assert MonthFigures.objects.get(month=month).income == Decimal(
            "10000.00"
        )  # as it was before the call
    with tenant_context(cast.B.id):
        assert MonthFigures.objects.get(month=month).income == Decimal("70.00")
    # The same period of two clients is each client's own, and two periods of one client in two items are fine.
    earlier = (timezone.localdate().replace(day=1) - timedelta(days=40)).strftime("%Y-%m")
    apart = batch(
        secret,
        "figures",
        [
            entry(AFM["A"], "11000.00"),
            entry(AFM["B"], "80.00"),
            {"afm": AFM["A"], "months": [{"month": earlier, "income": "1.00", "expenses": "1.00"}]},
        ],
    )
    assert apart.status_code == 200 and apart.json()["done"] == 3


def test_figures_that_came_with_a_report_never_replace_those_of_a_later_report(cast, jobs, monkeypatch):
    """The figures of a quarter's first report, arriving after those of its correction,
    stood on the client's first page beside the corrected report: both were read on one day, so their date could not
    order them. Sent with the report they were read from (`report`, its SHA-256), they follow the reports' own order:
    those of an earlier report are answered "superseded" and change nothing."""
    from tests.support.acts import page
    from tests.support.content import Office

    secret = key(cast, ["clients:read", "numbers:write"])[1]
    today = timezone.localdate()
    quarter = f"{today.year - 1}-Q3"
    assert (
        batch(secret, "figures/period", [{"afm": AFM["A"], "figures_period": "quarter"}]).status_code == 200
    )
    office = Office(cast, jobs, monkeypatch, auto=True)

    def report(income, source_ref="synthetic-quarter"):
        raw = f"AFM {AFM['A']} period {quarter} SYNTHETIC income {income}".encode()
        sent = office.send(raw, name=f"report-{quarter}.txt", period=quarter, source_ref=source_ref)
        return sent, hashlib.sha256(raw).hexdigest()

    def figures(income, **fields):
        answer = batch(
            secret,
            "figures",
            [
                {
                    "afm": AFM["A"],
                    "months": [{"quarter": quarter, "income": income, "expenses": "66000.00", **fields}],
                }
            ],
        )
        result = answer.json()["results"][0]
        return result["months"][0]["status"] if result["ok"] else result["error"]

    def first_page():
        return page(cast, "owner_a", "").context["picture"]["lines"][0]["amount"]

    first, first_sha = report("83000.00")
    # The first report's figures are held up on their way; meanwhile the office corrects the quarter.
    office.scan(), office.check()
    second, second_sha = report("93000.00")
    assert figures("93000.00", report=second_sha) == "pending"  # with their report, still in its checks
    office.scan(), office.check()
    assert (office.submission(first).version.status, office.submission(second).version.status) == (
        "superseded",
        "published",
    )
    assert figures("83000.00", report=first_sha) == "superseded"
    assert figures("83000.00", report=first_sha) == "superseded"  # and again, on a retry
    assert first_page() == Decimal("93000.00")
    with tenant_context(cast.A.id):
        kept = MonthFigures.objects.get(month=quarter)
        assert kept.income == Decimal("93000.00")
        assert AuditEvent.objects.filter(event="figures.saved").count() == 1
    # A report nobody sent for this quarter, or something that is no file's digest, saves nothing.
    assert figures("1.00", report="0" * 64) == "report_not_found"
    assert figures("1.00", report="not-a-digest") == "invalid_report"
    # The office's own entry is still the office's: kept, whatever comes with a report.
    from tests.support.acts import post

    typed = {"month": quarter, "income": "90.000,00", "expenses": "66.000,00"}
    assert post(cast, "admin", "office/figures/", typed).status_code in (200, 201, 302)
    assert figures("93000.00", report=second_sha) == "kept"
    assert first_page() == Decimal("90000.00")


def test_a_later_report_the_checks_stopped_orders_nothing_and_a_file_sent_again_is_the_way_back(
    cast, jobs, monkeypatch
):
    """F2's edges: a later file that never passed its checks is no correction, so the figures of the report before it
    are still saved; and the earlier file sent again is a new delivery, whose figures stand from then on."""
    from tests.support.content import Office

    secret = key(cast, ["clients:read", "numbers:write"])[1]
    quarter = f"{timezone.localdate().year - 1}-Q3"
    assert (
        batch(secret, "figures/period", [{"afm": AFM["A"], "figures_period": "quarter"}]).status_code == 200
    )
    office = Office(cast, jobs, monkeypatch, auto=True)

    def report(income, afm=AFM["A"]):
        raw = f"AFM {afm} period {quarter} SYNTHETIC income {income}".encode()
        sent = office.send(raw, name=f"report-{quarter}.txt", period=quarter, source_ref="synthetic-quarter")
        office.scan(), office.check()
        return office.submission(sent), hashlib.sha256(raw).hexdigest()

    def figures(income, digest):
        answer = batch(
            secret,
            "figures",
            [
                {
                    "afm": AFM["A"],
                    "months": [
                        {"quarter": quarter, "income": income, "expenses": "66000.00", "report": digest}
                    ],
                }
            ],
        )
        return answer.json()["results"][0]["months"][0]["status"]

    first, first_sha = report("83000.00")
    stopped, _stopped_sha = report(
        "77000.00", afm=AFM["B"]
    )  # its words name another client: the checks stop it
    assert (first.status, stopped.status) == ("published", "exception")
    assert figures("83000.00", first_sha) == "saved"
    second, second_sha = report("93000.00")
    assert second.status == "published" and figures("93000.00", second_sha) == "saved"
    assert figures("83000.00", first_sha) == "superseded"
    again, again_sha = report("83000.00")  # the first file once more: the deliberate way back to it
    assert again.id != first.id and again_sha == first_sha and again.status == "published"
    assert figures("83000.00", first_sha) == "saved"
    assert figures("93000.00", second_sha) == "superseded"
    with tenant_context(cast.A.id):
        assert MonthFigures.objects.get(month=quarter).income == Decimal("83000.00")


class Quarter:
    """A client on quarters and the office's automation, for the figures that come with a report: `report` sends
    a report file of the quarter, `figures` sends the quarter's figures and answers the server's word for them."""

    def __init__(self, cast, jobs, monkeypatch):
        from tests.support.content import Office

        self.cast = cast
        self.secret = key(cast, ["clients:read", "numbers:write", "files:write", "content:read"])[1]
        self.period = f"{timezone.localdate().year - 1}-Q3"
        changed = batch(self.secret, "figures/period", [{"afm": AFM["A"], "figures_period": "quarter"}])
        assert changed.status_code == 200
        self.office = Office(cast, jobs, monkeypatch, auto=True)

    def report(self, income, source_ref="synthetic-quarter", through=True, model=None, afm=AFM["A"]):
        """(delivery id, the file's SHA-256); `through`: scanned and checked as well."""
        raw = f"AFM {afm} period {self.period} SYNTHETIC income {income}".encode()
        sent = self.office.send(
            raw, name=f"report-{self.period}.txt", period=self.period, source_ref=source_ref
        )
        if through:
            self.office.scan(), self.office.check(model)
        return sent, hashlib.sha256(raw).hexdigest()

    def figures(self, income, **fields):
        month = {"quarter": self.period, "income": income, "expenses": "66000.00", **fields}
        answer = batch(self.secret, "figures", [{"afm": AFM["A"], "months": [month]}])
        result = answer.json()["results"][0]
        return result["months"][0]["status"] if result["ok"] else result["error"]

    def first_page(self):
        from tests.support.acts import page

        picture = page(self.cast, "owner_a", "").context["picture"]
        return picture["lines"][0]["amount"] if picture and picture["lines"] else None

    def delivery(self, ident):
        return self.office.submission(ident)

    def kept(self):
        with tenant_context(self.cast.A.id):
            return MonthFigures.objects.filter(month=self.period).first()

    def saves(self):
        with tenant_context(self.cast.A.id):
            return AuditEvent.objects.filter(event="figures.saved").count()


def test_figures_of_a_replaced_report_stay_out_whatever_became_of_a_later_copy_of_its_file(
    cast, jobs, monkeypatch
):
    """The report the figures name was looked up by its file's digest, the newest
    delivery of that file first. The quarter's first report (83.000) had been replaced by a correction (93.000); the
    first file was then sent once more under another reference and refused as a duplicate, and that refused copy
    became "the report" of the first figures: nothing later stood in its deliverable, so they were saved over the
    correction's, and the first page showed 83.000 beside the report that says 93.000. Figures follow the delivery
    they came with, named by its id (`delivery`) or found among the client's reports of that file; a copy the checks
    refused is no report."""
    quarter = Quarter(cast, jobs, monkeypatch)
    first, first_sha = quarter.report("83000.00")
    assert quarter.figures("83000.00", report=first_sha, delivery=first) == "saved"
    second, second_sha = quarter.report("93000.00")
    assert quarter.figures("93000.00", report=second_sha, delivery=second) == "saved"
    copy, copy_sha = quarter.report("83000.00", source_ref="synthetic-quarter-again")
    refused = quarter.delivery(copy)
    assert copy_sha == first_sha and refused.status == "exception"
    assert "duplicate" in refused.script_checks["errors"]
    # The first report's figures once more, as a retry of that send would bring them.
    assert quarter.figures("83000.00", report=first_sha) == "superseded"
    assert quarter.first_page() == Decimal("93000.00")
    assert quarter.figures("83000.00", report=first_sha, delivery=first) == "superseded"
    assert quarter.figures("83000.00", report=first_sha, delivery=copy) == "rejected"
    assert quarter.first_page() == Decimal("93000.00") and quarter.saves() == 2
    assert quarter.kept().report_id == quarter.delivery(second).id  # whose figures the client reads
    # The correction's own figures again change nothing, with its delivery named or without.
    assert quarter.figures("93000.00", report=second_sha, delivery=second) == "unchanged"
    assert quarter.figures("93000.00", report=second_sha) == "unchanged"
    # A delivery that is not this file's, not this period's or not this client's is no report of these figures.
    assert quarter.figures("93000.00", report=second_sha, delivery=first) == "report_not_found"
    assert quarter.figures("93000.00", report=second_sha, delivery="not-an-id") == "invalid_delivery"
    elsewhere = report(cast.B, title="SYNTHETIC report of another client", period=quarter.period)
    with tenant_context(cast.B.id):
        other = Submission.objects.create(  # another client's delivery of a file with the same digest
            document=elsewhere.document,
            deliverable=elsewhere.deliverable,
            period=quarter.period,
            expected_afm=cast.B.afm,
            expected_sha256=second_sha,
            idempotency_key="synthetic-elsewhere",
            status="published",
            version=elsewhere,
            sequence=1,
        )
    assert quarter.figures("93000.00", report=second_sha, delivery=str(other.id)) == "report_not_found"
    assert quarter.first_page() == Decimal("93000.00") and quarter.saves() == 2


def test_figures_wait_for_their_report_and_never_show_for_one_the_checks_stopped(cast, jobs, monkeypatch):
    """Figures were saved the moment they arrived, whatever became of their report. A
    correction saying 93.000 failed its check: the report of 83.000 stayed the client's current one, and the first
    page showed 93.000. Figures that come with a report wait with it ("pending") and reach the first page when it is
    published; with a report the checks stop they are dropped, and the page keeps what it showed."""
    from tests.support.content import Model

    quarter = Quarter(cast, jobs, monkeypatch)
    first, first_sha = quarter.report("83000.00", through=False)
    assert quarter.figures("83000.00", report=first_sha, delivery=first) == "pending"
    assert quarter.first_page() is None and quarter.saves() == 0  # nothing shows before its report does
    assert (
        quarter.figures("83000.00", report=first_sha, delivery=first) == "pending"
    )  # a retry: still waiting
    quarter.office.scan(), quarter.office.check()
    assert quarter.delivery(first).status == "published"
    assert quarter.first_page() == Decimal("83000.00") and quarter.saves() == 1
    assert quarter.kept().report_id == quarter.delivery(first).id
    assert quarter.delivery(first).month_enc == b""  # nothing kept twice
    assert quarter.figures("83000.00", report=first_sha, delivery=first) == "unchanged"
    # A correction whose check fails: its figures wait with it and go with it.
    stopped, stopped_sha = quarter.report("93000.00", through=False)
    assert quarter.figures("93000.00", report=stopped_sha, delivery=stopped) == "pending"
    assert quarter.first_page() == Decimal("83000.00")
    quarter.office.scan()
    quarter.office.check(Model(afm={"afm": "", "period": "", "evidence": "", "conflicts": ["SYNTHETIC"]}))
    assert quarter.delivery(stopped).status == "exception"
    assert quarter.delivery(stopped).month_enc == b"" and quarter.delivery(stopped).month_key == ""
    assert quarter.first_page() == Decimal("83000.00") and quarter.saves() == 1
    assert quarter.figures("93000.00", report=stopped_sha, delivery=stopped) == "rejected"
    assert quarter.figures("93000.00", report=stopped_sha) == "rejected"
    assert quarter.first_page() == Decimal("83000.00")
    # The corrected file that passes: its figures show when it is published, not before.
    passed, passed_sha = quarter.report("94000.00", through=False)
    assert (
        quarter.figures("94000.00", report=passed_sha) == "pending"
    )  # found by its file: the one delivery of it
    assert quarter.first_page() == Decimal("83000.00")
    quarter.office.scan(), quarter.office.check()
    assert quarter.first_page() == Decimal("94000.00") and quarter.saves() == 2
    assert quarter.kept().report_id == quarter.delivery(passed).id
    with tenant_context(cast.A.id):
        saved = AuditEvent.objects.filter(event="figures.saved").latest("sequence")
        assert saved.metadata["report"] == passed and saved.actor_kind == "automation"
        assert "94000" not in json.dumps(saved.metadata)  # never an amount in the trail


def test_a_report_has_one_set_of_figures_and_the_offices_own_stay_the_offices(cast, jobs, monkeypatch):
    """An unchanged report of 93.000 sent with other figures was taken, and the first
    page showed 78.000 beside it. The figures that came with a report are that report's: another set naming the same
    delivery is refused, while it waits and after it is published; a corrected report brings its own. What the office
    typed or marked final stays, also against figures that waited for their report."""
    from tests.support.acts import post

    quarter = Quarter(cast, jobs, monkeypatch)
    first, first_sha = quarter.report("93000.00", through=False)
    assert quarter.figures("93000.00", report=first_sha, delivery=first) == "pending"
    assert quarter.figures("78000.00", report=first_sha, delivery=first) == "report_figures_differ"
    quarter.office.scan(), quarter.office.check()
    assert quarter.first_page() == Decimal("93000.00")
    assert quarter.figures("78000.00", report=first_sha, delivery=first) == "report_figures_differ"
    assert quarter.figures("78000.00", report=first_sha) == "report_figures_differ"
    assert quarter.figures("93000.00", report=first_sha, vat="12.00") == "report_figures_differ"
    assert quarter.first_page() == Decimal("93000.00") and quarter.saves() == 1
    # The office types the quarter itself while a correction is in its checks: its figures do not take their place.
    second, second_sha = quarter.report("95000.00", through=False)
    assert quarter.figures("95000.00", report=second_sha, delivery=second) == "pending"
    typed = {"month": quarter.period, "income": "90.000,00", "expenses": "66.000,00"}
    assert post(cast, "admin", "office/figures/", typed).status_code in (200, 201, 302)
    quarter.office.scan(), quarter.office.check()
    assert quarter.delivery(second).status == "published"
    assert quarter.first_page() == Decimal("90000.00")
    assert quarter.kept().source == "office" and quarter.kept().report_id is None
    assert quarter.figures("95000.00", report=second_sha, delivery=second) == "kept"
    assert quarter.delivery(second).month_enc == b""


def test_figures_of_a_withdrawn_report_or_of_one_a_later_file_overtook_are_not_saved(
    cast, jobs, monkeypatch, scanner
):
    """F2 with F7: figures that waited with a report a later one overtook go with it, and those of a report the
    office withdrew are not saved after the withdrawal. The folder's listing names each report's delivery, so the
    office's systems can name the exact one."""
    from apps.documents.tasks import scan_document
    from tests.support.acts import post

    quarter = Quarter(cast, jobs, monkeypatch)
    scanner.mode = "down"
    late, late_sha = quarter.report("81000.00", through=False)
    quarter.office.scan()
    assert quarter.delivery(late).status == "received"  # its scan waits for the scanner
    assert quarter.figures("81000.00", report=late_sha, delivery=late) == "pending"
    scanner.mode = "ok"
    current, current_sha = quarter.report("82000.00")
    assert quarter.figures("82000.00", report=current_sha, delivery=current) == "saved"
    waiting = str(quarter.delivery(late).document_id)
    scan_document(business_id=str(cast.A.id), document_id=waiting)  # the earlier file's scan ends now
    overtaken = quarter.delivery(late)
    assert overtaken.status == "superseded" and overtaken.month_enc == b""
    assert quarter.first_page() == Decimal("82000.00")
    assert quarter.figures("81000.00", report=late_sha, delivery=late) == "superseded"
    listed = api(quarter.secret).get(f"/api/office/clients/{AFM['A']}/files/?on=folder").json()["files"]
    assert [row["delivery"] for row in listed if row["sha256"] == current_sha] == [current]
    # Withdrawn by the office: its figures, arriving after, are not saved.
    version = quarter.delivery(current).version_id
    note = {"note": "SYNTHETIC λάθος αρχείο"}
    assert post(cast, "admin", f"office/versions/{version}/withdraw/", note).status_code == 200
    assert quarter.figures("82000.00", report=current_sha, delivery=current) == "withdrawn"
    assert quarter.figures("82500.00", report=current_sha) == "withdrawn"  # whatever they say
    # What it had brought left the first page with it. The trail keeps that they left and why, never an amount.
    assert quarter.first_page() is None and quarter.kept() is None
    assert quarter.saves() == 1
    with tenant_context(cast.A.id):
        left = AuditEvent.objects.get(event="figures.removed")
        assert (left.metadata["month"], left.metadata["reason"], left.metadata["report"]) == (
            quarter.period,
            "report_withdrawn",
            current,
        )
        assert "82000" not in json.dumps(left.metadata) and left.actor_id == cast.admin.id


def test_a_report_that_takes_anothers_place_never_leaves_that_ones_figures_on_the_first_page(
    cast, jobs, monkeypatch
):
    """The office's systems sent a corrected report, and the call that carried its
    figures never arrived. The correction (93.000) passed its checks and was published, and the first page went on
    showing the 83.000 that had come with the report it replaced, until the office sent again. Figures that came
    with a report leave the first page when a report without figures of its own takes that report's place: the office
    is told, and the correction's figures show once they arrive. What the office typed or marked final stays."""
    from apps.numbers.services import finalize_month
    from apps.publishing.services import FIGURES_LEFT

    quarter = Quarter(cast, jobs, monkeypatch)
    first, first_sha = quarter.report("83000.00")
    assert quarter.figures("83000.00", report=first_sha, delivery=first) == "saved"
    assert quarter.first_page() == Decimal("83000.00")
    second, second_sha = quarter.report("93000.00")  # the correction: its figures were lost on the way
    assert quarter.delivery(second).status == "published"
    assert quarter.first_page() is None and quarter.kept() is None  # never 83.000 beside the report of 93.000
    with tenant_context(cast.A.id):
        left = AuditEvent.objects.get(event="figures.removed")
        assert (left.metadata["month"], left.metadata["reason"], left.metadata["report"]) == (
            quarter.period,
            "report_replaced",
            first,
        )
        assert "83000" not in json.dumps(left.metadata) and left.actor_kind == "automation"
        told = Notification.objects.filter(recipient=cast.admin, event_key=f"figures-left:{second}")
        assert told.exists() and all(notice.action_text == FIGURES_LEFT for notice in told)
        assert "83" not in FIGURES_LEFT
    # The replaced report's figures once more, as a retry of the first send would bring them: no way back.
    assert quarter.figures("83000.00", report=first_sha, delivery=first) == "superseded"
    assert quarter.first_page() is None
    # The office's systems send again: the correction's figures show with it.
    assert quarter.figures("93000.00", report=second_sha, delivery=second) == "saved"
    assert quarter.first_page() == Decimal("93000.00")
    assert quarter.kept().report_id == quarter.delivery(second).id
    # The office marks the quarter final: one more report without figures leaves what the office stands behind.
    with tenant_context(cast.A.id):
        finalize_month(quarter.period, cast.admin, MonthFigures.objects.get(month=quarter.period).seen)
    third, _third_sha = quarter.report("95000.00")
    assert quarter.delivery(third).status == "published"
    assert quarter.first_page() == Decimal("93000.00") and quarter.kept().final
    with tenant_context(cast.A.id):
        assert AuditEvent.objects.filter(event="figures.removed").count() == 1
        assert not Notification.objects.filter(event_key=f"figures-left:{third}").exists()


def together(quarter, income, name_key, figures=None, expect=201, secret=None, **fields):
    """A report file of the quarter through the office's key, with the quarter's figures in the same call."""
    raw = f"AFM {AFM['A']} period {quarter.period} SYNTHETIC income {income}".encode()
    meta = {
        "title": "SYNTHETIC τριμηνιαία αναφορά",
        "period": quarter.period,
        "sha256": hashlib.sha256(raw).hexdigest(),
        "key": name_key,
        "source_ref": "synthetic-quarter",
        **fields,
    }
    if figures is not None:
        meta["figures"] = figures
    answer = api(secret or quarter.secret).post(
        f"/api/office/clients/{AFM['A']}/files/",
        {
            "file": SimpleUploadedFile(f"report-{quarter.period}.txt", raw, content_type="text/plain"),
            "metadata": json.dumps(meta, ensure_ascii=False),
        },
    )
    assert answer.status_code == expect, answer.content
    return answer.json()


def test_a_report_and_its_figures_sent_in_one_call_are_kept_in_one_step(cast, jobs, monkeypatch):
    """A report and its figures went in two calls, and a connection that dropped
    between them left the report without them. `figures` in the file's own call: the period's figures are kept with
    that delivery in the same step, wait with it and show when it is published. The call again under its key is
    answered as the first. Figures that cannot be taken are answered with why in that same call and the file is
    kept, as when they came in a call of their own; a report published without figures of its own never stands
    beside those of the report it replaced."""
    quarter = Quarter(cast, jobs, monkeypatch)

    def amounts(income, **more):
        return {"quarter": quarter.period, "income": income, "expenses": "66000.00", **more}

    def stored():
        with tenant_context(cast.A.id):
            return Submission.objects.count(), AuditEvent.objects.filter(event="figures.held").count()

    first = together(quarter, "83000.00", "q-1", amounts("83000.00"))
    assert (first["status"], first["created"], first["figures"]) == ("received", True, "pending")
    assert quarter.first_page() is None and stored() == (1, 1)
    quarter.office.scan(), quarter.office.check()
    assert quarter.delivery(first["id"]).status == "published"
    assert quarter.first_page() == Decimal("83000.00")
    # The correction and its figures together: the first page moves with the report, never before and never without.
    second = together(quarter, "93000.00", "q-2", amounts("93000.00"))
    assert second["figures"] == "pending" and quarter.first_page() == Decimal("83000.00")
    quarter.office.scan(), quarter.office.check()
    assert quarter.delivery(second["id"]).status == "published"
    assert quarter.first_page() == Decimal("93000.00")
    assert quarter.kept().report_id == quarter.delivery(second["id"]).id
    with tenant_context(cast.A.id):
        assert not AuditEvent.objects.filter(event="figures.removed").exists()
    # The same call again is answered as the first, with where its figures stand; other figures under it are refused.
    again = together(quarter, "93000.00", "q-2", amounts("93000.00"), expect=200)
    assert (again["id"], again["created"], again["figures"]) == (second["id"], False, "unchanged")
    other = together(quarter, "93000.00", "q-2", amounts("78000.00"), expect=200)
    assert other["figures"]["error"] == "report_figures_differ" and other["figures"]["message"]
    assert quarter.first_page() == Decimal("93000.00")
    # Figures that cannot be taken: the file is kept and the answer says why, and nothing of them is kept.
    files_only = key(cast, ["clients:read", "files:write"])[1]
    before = stored()
    for place, (figures, code, more) in enumerate(
        (
            ({"quarter": quarter.period, "income": "70001.00"}, "invalid_amount", {}),  # no expenses
            (amounts("70002.00", quarter=f"{quarter.period[:4]}-Q2"), "figures_of_another_period", {}),
            ("70003.00", "invalid_figures", {}),
            (amounts("70004.00"), "figures_need_a_report", {"category": "bank"}),
            (amounts("70005.00"), "office_key_scope", {"secret": files_only}),
            # Well formed and no day of the calendar: it had cost the file, with a bare 400 (reading of round four).
            (amounts("70006.00", as_of=f"{quarter.period[:4]}-09-31"), "invalid_as_of", {}),
        )
    ):
        answer = together(
            quarter,
            f"7000{place + 1}.00",
            f"other-{place}",
            figures,
            source_ref=f"synthetic-other-{place}",
            **more,
        )
        assert answer["created"] is True and answer["figures"]["error"] == code, answer
        assert stored() == (before[0] + place + 1, before[1])
    assert quarter.first_page() == Decimal("93000.00")
    # A correction whose figures could not be taken is the client's report once published, and the figures of the
    # report it replaced do not stay beside it.
    third = together(quarter, "95000.00", "q-3", {"quarter": quarter.period, "income": "95000.00"})
    assert third["figures"]["error"] == "invalid_amount"
    quarter.office.scan()
    for _waiting in range(7):  # the six files above and this one: the worker checks one at a time
        quarter.office.check()
    assert quarter.delivery(third["id"]).status == "published"
    assert quarter.first_page() is None and quarter.kept() is None
    with tenant_context(cast.A.id):
        left = AuditEvent.objects.get(event="figures.removed")
        assert (left.metadata["reason"], left.metadata["report"]) == ("report_replaced", second["id"])
    # The call again with figures the server takes finishes the send: the same delivery, now with its figures.
    late = together(quarter, "95000.00", "q-3", amounts("95000.00"), expect=200)
    assert (late["id"], late["created"], late["figures"]) == (third["id"], False, "saved")
    assert quarter.first_page() == Decimal("95000.00")
    assert quarter.kept().report_id == quarter.delivery(third["id"]).id


def test_figures_that_meet_the_offices_own_at_publication_stay_out_and_the_office_is_told(
    cast, jobs, monkeypatch
):
    """Independent reading of round four: the office had marked the quarter final; a correction came
    with other figures in its call, which answered "pending"; at publication the office's figures stayed, as they
    must, and nobody learned that the client now read them beside a report that says otherwise. The office's people
    are told then, in fixed words; figures that say what the office's say tell nobody."""
    from apps.numbers.services import finalize_month
    from apps.publishing.services import FIGURES_KEPT

    quarter = Quarter(cast, jobs, monkeypatch)

    def amounts(income):
        return {"quarter": quarter.period, "income": income, "expenses": "66000.00"}

    def told(delivery):
        with tenant_context(cast.A.id):
            notices = Notification.objects.filter(recipient=cast.admin, event_key=f"figures-kept:{delivery}")
            return {notice.action_text for notice in notices}  # one row for each channel, the same words

    first = together(quarter, "83000.00", "q-1", amounts("83000.00"))
    quarter.office.scan(), quarter.office.check()
    assert quarter.first_page() == Decimal("83000.00") and told(first["id"]) == set()
    with tenant_context(cast.A.id):
        finalize_month(quarter.period, cast.admin, MonthFigures.objects.get(month=quarter.period).seen)
    second = together(quarter, "93000.00", "q-2", amounts("93000.00"))
    assert second["figures"] == "pending"
    quarter.office.scan(), quarter.office.check()
    assert quarter.delivery(second["id"]).status == "published"
    assert quarter.first_page() == Decimal("83000.00") and quarter.kept().final  # the office's own stand
    assert told(second["id"]) == {FIGURES_KEPT}
    # The same send again says where its figures stand now.
    again = together(quarter, "93000.00", "q-2", amounts("93000.00"), expect=200)
    assert again["figures"] == "kept"
    # Another file of the quarter whose figures say what the office's say: nothing differs, nobody is told.
    third = together(quarter, "83000.0", "q-3", amounts("83000.00"))
    quarter.office.scan(), quarter.office.check()
    assert quarter.delivery(third["id"]).status == "published"
    assert quarter.first_page() == Decimal("83000.00") and told(third["id"]) == set()
    with tenant_context(cast.A.id):
        assert not AuditEvent.objects.filter(event="figures.removed").exists()
        assert not Notification.objects.filter(event_key__startswith="figures-left:").exists()


def test_an_automations_report_takes_its_figures_in_the_same_call_too(cast, jobs, monkeypatch):
    """F2, the office's own automation (api/import/): `figures` in the metadata, for a key that may send numbers.
    From a key that may not, the file is kept and the answer says the figures were not taken."""
    from core.runtime import decrypt_text
    from tests.support.world import service_key, worker_headers

    quarter = Quarter(cast, jobs, monkeypatch)

    def sent(token, income, figures, expect=201, name_key=None):
        raw = f"AFM {AFM['A']} period {quarter.period} SYNTHETIC income {income}".encode()
        meta = {
            "title": "SYNTHETIC τριμηνιαία αναφορά",
            "source_ref": "synthetic-quarter",
            "period": quarter.period,
            "afm": AFM["A"],
            "sha256": hashlib.sha256(raw).hexdigest(),
            "idempotency_key": name_key or f"automation-{income}",
            "figures": figures,
        }
        answer = Client(REMOTE_ADDR=random_ip()).post(
            f"/b/{cast.A.id}/api/import/",
            {"file": SimpleUploadedFile("report.txt", raw), "metadata": json.dumps(meta, ensure_ascii=False)},
            headers=worker_headers(token),
        )
        assert answer.status_code == expect, answer.content
        return answer.json()

    figures = {"quarter": quarter.period, "income": "83000.00", "expenses": "66000.00"}
    both = service_key([cast.A.id], ["publish:write", "publish:auto", "numbers:write"])[1]
    files_only = service_key([cast.A.id], ["publish:write", "publish:auto"])[1]
    first = sent(files_only, "83000.00", figures)
    assert first["created"] is True and first["figures"]["error"] == "figures_scope_required"
    with tenant_context(cast.A.id):
        assert not AuditEvent.objects.filter(event="figures.held").exists()
    # The same delivery again from a key that may send numbers: its figures are kept with it.
    again = sent(both, "83000.00", figures, expect=200)
    assert (again["id"], again["created"], again["figures"]) == (first["id"], False, "pending")
    quarter.office.scan(), quarter.office.check()
    assert quarter.first_page() == Decimal("83000.00")
    with tenant_context(cast.A.id):
        kept = Submission.objects.get(id=first["id"])
        words = json.loads(decrypt_text(kept.metadata_enc, "submission", kept.business_id, kept.id))
        assert "figures" not in words  # kept once, with the delivery, never among the file's words as well


def test_a_deliverable_sent_for_every_month_keeps_the_earlier_months_figures(cast, jobs, monkeypatch):
    """F2, round four: figures leave the first page with the report they came with only when a report of the same
    deliverable and period takes its place, or the office withdraws it. An office's system that sends each month's
    report under one `source_ref` replaces last month's report with this month's: last month's figures are still
    that month's, and stay."""
    from datetime import timedelta
    from types import SimpleNamespace
    from tests.support.content import Office

    office = Office(cast, jobs, monkeypatch, auto=True)
    secret = key(cast, ["clients:read", "numbers:write", "files:write", "content:read"])[1]
    last = timezone.localdate().replace(day=1) - timedelta(days=1)
    before = last.replace(day=1) - timedelta(days=1)
    earlier, later = (SimpleNamespace(period=f"{day:%Y-%m}", secret=secret) for day in (before, last))

    def sent(month, income, name_key, with_figures=True):
        figures = {"month": month.period, "income": income, "expenses": "500.00"} if with_figures else None
        answer = together(month, income, name_key, figures, source_ref="synthetic-monthly")
        office.scan(), office.check()
        assert office.submission(answer["id"]).status == "published"
        return answer

    def first_page():
        with tenant_context(cast.A.id):
            return {row.month: row.income for row in MonthFigures.objects.all()}

    sent(earlier, "1000.00", "monthly-1")
    sent(later, "2000.00", "monthly-2")
    assert first_page() == {earlier.period: Decimal("1000.00"), later.period: Decimal("2000.00")}
    with tenant_context(cast.A.id):
        assert not AuditEvent.objects.filter(event="figures.removed").exists()
    # The later month's report corrected, its figures lost on the way: that month's leave, the earlier month's stay.
    sent(later, "2500.00", "monthly-3", with_figures=False)
    assert first_page() == {earlier.period: Decimal("1000.00")}
    with tenant_context(cast.A.id):
        left = AuditEvent.objects.get(event="figures.removed")
        assert (left.metadata["month"], left.metadata["reason"]) == (later.period, "report_replaced")


def test_a_file_sent_again_under_its_key_is_answered_with_where_its_report_stands_now(
    cast, jobs, monkeypatch
):
    """A report sent again under its key was answered `published` after a correction had replaced it."""
    from tests.support.content import Office

    secret = key(cast, ["clients:read", "files:write"])[1]
    office = Office(cast, jobs, monkeypatch)

    def sent(income, name_key):
        raw = f"AFM {AFM['A']} period 2026-09 SYNTHETIC income {income}".encode()
        meta = {
            "title": "SYNTHETIC μηνιαία αναφορά",
            "period": "2026-09",
            "sha256": hashlib.sha256(raw).hexdigest(),
            "key": name_key,
            "source_ref": "synthetic-monthly",
        }
        answer = api(secret).post(
            f"/api/office/clients/{AFM['A']}/files/",
            {
                "file": SimpleUploadedFile("report-2026-09.txt", raw, content_type="text/plain"),
                "metadata": json.dumps(meta, ensure_ascii=False),
            },
        )
        assert answer.status_code in (200, 201), answer.content
        return answer.json()

    first = sent("100", "monthly-1")
    assert (first["status"], first["created"]) == ("received", True)
    office.scan(), office.check()
    assert sent("100", "monthly-1")["status"] == "published"
    correction = sent("120", "monthly-2")
    office.scan(), office.check()
    assert sent("120", "monthly-2")["status"] == "published"
    again = sent("100", "monthly-1")
    assert (again["id"], again["status"], again["created"]) == (first["id"], "superseded", False)
    assert again["gone"] is False  # the correction stands in its place: the client reads that one
    with tenant_context(cast.A.id):
        from apps.publishing.services import withdraw

        withdraw(Submission.objects.get(id=correction["id"]).version_id, cast.admin, "SYNTHETIC λάθος αρχείο")
    taken = sent("120", "monthly-2")
    assert (taken["status"], taken["gone"]) == ("withdrawn", True)
    # The correction withdrawn, the client reads no report of this deliverable: the first one's key says so, and the
    # same file under a new key is the way back to it.
    lost = sent("100", "monthly-1")
    assert (lost["id"], lost["status"], lost["created"], lost["gone"]) == (
        first["id"],
        "superseded",
        False,
        True,
    )
    back = sent("100", "monthly-3")
    assert (back["status"], back["created"], back["gone"]) == ("received", True, False)
    office.scan(), office.check()
    assert sent("100", "monthly-3")["status"] == "published"
    replaced = sent("100", "monthly-1")  # a report stands again, and the first entry is replaced by it
    assert (replaced["status"], replaced["gone"]) == ("superseded", False)


# Every batch listed and sorted every client the assistant handles to find the few it named --


def test_a_batch_reads_only_the_clients_it_names_and_answers_each_as_before(cast, monkeypatch):
    from core import office_api

    _item, secret = key(cast, ["numbers:write"])
    unassign_staff(cast.admin, assistant(cast).id, cast.B.id, cast.devices["admin"])
    month = last_month()
    earlier = (timezone.localdate().replace(day=1) - timedelta(days=40)).strftime("%Y-%m")
    months = [{"month": month, "income": "1000.00", "expenses": "400.00"}]
    listed, real = [], office_api.handled
    monkeypatch.setattr(office_api, "handled", lambda given: listed.append(given) or real(given))
    answer = batch(
        secret,
        "figures",
        [
            {"afm": AFM["A"], "months": months},
            {"afm": AFM["B"], "months": months},  # the assistant was taken off this client
            {"afm": AFM["C"], "months": months},  # not a client of this office
            {"afm": "12345", "months": months},
            {"afm": 94000001, "months": months},
            {"months": months},
            {
                "afm": AFM["A"],
                "months": [{**months[0], "month": earlier}],
            },  # the same client again, another month
        ],
    )
    results = answer.json()["results"]
    assert answer.status_code == 207 and listed == []
    assert [row["ok"] for row in results] == [True, False, False, False, False, False, True]
    assert [row["error"] for row in results[1:6]] == ["client_not_found"] * 5
    assert [row["afm"] for row in results] == [AFM["A"], AFM["B"], AFM["C"], "12345", None, None, AFM["A"]]
    assert [results[0]["months"][0]["status"], results[6]["months"][0]["status"]] == ["saved", "saved"]
    with tenant_context(cast.A.id):
        assert {item.month: item.income for item in MonthFigures.objects.all()} == {
            month: Decimal("1000.00"),
            earlier: Decimal("1000.00"),
        }
    with tenant_context(cast.B.id):
        assert not MonthFigures.objects.filter(month=month).exists()


def test_an_expired_report_retried_never_overwrites_newer_figures(cast, jobs, monkeypatch):
    """After 30-day folder expiry clears a delivery's month_key, retrying the
    expired report with old figures (combined upload or standalone figures/) must return `gone` and never overwrite
    newer provisional figures on the client's first page."""
    from apps.audit.services import lock_audit_chain
    from apps.documents.services import expire_folder
    from tests.support.content import Office

    secret = key(cast, ["clients:read", "files:write", "numbers:write"])[1]
    office = Office(cast, jobs, monkeypatch)
    month = last_month()
    old_raw = f"AFM {AFM['A']} period {month} SYNTHETIC income 83000.00".encode()
    old_sha = hashlib.sha256(old_raw).hexdigest()
    old_figures = {"month": month, "income": "83000.00", "expenses": "1000.00"}

    def send_old():
        meta = {
            "title": "SYNTHETIC μηνιαία αναφορά",
            "period": month,
            "sha256": old_sha,
            "key": "expired-f2-1",
            "source_ref": "synthetic-expired-f2",
            "figures": old_figures,
        }
        response = api(secret).post(
            f"/api/office/clients/{AFM['A']}/files/",
            {
                "file": SimpleUploadedFile("report.txt", old_raw, content_type="text/plain"),
                "metadata": json.dumps(meta, ensure_ascii=False),
            },
        )
        assert response.status_code in (200, 201), response.content
        return response.json()

    first = send_old()
    office.scan(), office.check()
    assert office.submission(first["id"]).status == "published"
    with tenant_context(cast.A.id):
        assert MonthFigures.objects.get(month=month).income == Decimal("83000.00")
        # Real 30-day folder expiry purges the document and clears month_key on the submission.
        lock_audit_chain()
        assert expire_folder(timezone.now() + timedelta(days=35)) == 1
        sub = Submission.objects.select_related("document").get(id=first["id"])
        assert sub.document.purged_at is not None and sub.month_key == ""

    # Newer provisional figures arrive (e.g. from a myDATA sync or newer report).
    updated = batch(
        secret,
        "figures",
        [{"afm": AFM["A"], "months": [{"month": month, "income": "93000.00", "expenses": "1000.00"}]}],
    )
    assert updated.status_code == 200
    with tenant_context(cast.A.id):
        assert MonthFigures.objects.get(month=month).income == Decimal("93000.00")

    # Retrying the expired report with its old figures in one call must not overwrite 93,000.
    retried = send_old()
    assert (retried["gone"], retried["figures"]) == (True, "gone")
    with tenant_context(cast.A.id):
        assert MonthFigures.objects.get(month=month).income == Decimal("93000.00")

    # Standalone figures/ call naming the expired delivery must also answer `gone` and leave 93,000 untouched.
    standalone = batch(
        secret,
        "figures",
        [
            {
                "afm": AFM["A"],
                "months": [{**old_figures, "report": old_sha, "delivery": first["id"]}],
            }
        ],
    )
    assert standalone.status_code == 200
    assert standalone.json()["results"][0]["months"][0]["status"] == "gone"
    with tenant_context(cast.A.id):
        assert MonthFigures.objects.get(month=month).income == Decimal("93000.00")
