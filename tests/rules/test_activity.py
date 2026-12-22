"""ACTIVITY: what happened at a client, for the office's administrators and its agent (apps/audit/activity.py).
«Εξαγωγή δραστηριότητας» on the client's office page gives a CSV for Excel, to administrators only, and is itself in
the client's audit trail; a key that allows `activity:read` (off unless ticked) reads the same lines, and the device
and people changes alone, as the assistant by its rights at the client; the agent connector offers both. Every line
obeys the reader's rights, at the time the chain vouches for, and never carries what anyone wrote. Synthetic data
only."""

import csv
import io
import re
from datetime import timedelta
from types import SimpleNamespace
import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from apps.accounts.models import Device
from apps.ai_jobs.models import AutoAnswerTopic
from apps.audit import activity
from apps.audit.models import AuditEvent
from apps.audit.services import record, verify_chain
from apps.businesses.models import FirmStaff, Membership
from apps.documents.models import Document
from apps.publishing.models import Version
from core import office_api
from core.errors import DomainError
from core.tenancy import tenant_context
from tests.rules.test_office_api import api, assistant, key
from tests.rules.test_office_mcp import call, connector
from tests.support.acts import post, send, set_rights
from tests.support.ceremony import JSON
from tests.support.content import Model, report, run_worker, stored
from tests.support.world import AFM, NO_PAYROLL
from tools import office_mcp

RF = "RF18 5390 0754 7034"  # synthetic, with a valid ISO 11649 check
HEADERS = ["Ώρα", "Ποιος", "Ενέργεια", "Τι", "Συσκευή"]
TIME = re.compile(r"\d{2}/\d{2}/\d{4} \d{2}:\d{2}:\d{2}")


def export(cast, who="admin", business=None, headers=None, **period):
    return cast.client(who).get(cast.page(business or cast.A, "office/activity/"), period, headers=headers)


def rows(response):
    """The CSV as Excel reads it: UTF-8 with its mark, `;` between fields."""
    assert response.status_code == 200, response.content if not response.streaming else ""
    content = b"".join(response.streaming_content)
    assert content.startswith(bytes([0xEF, 0xBB, 0xBF]))
    table = list(csv.reader(io.StringIO(content[3:].decode("utf-8")), delimiter=";"))
    assert table[0] == HEADERS
    return table[1:]


def lines(table, action):
    return [row for row in table if row[2] == action]


def at(monkeypatch, when, *acts):
    """Events recorded as if at `when`: the time the chain vouches for (metadata "at"), not the row's own."""
    import apps.audit.services as services

    with monkeypatch.context() as patched:
        patched.setattr(services, "timezone", SimpleNamespace(now=lambda: when))
        for act in acts:
            act()


def viewed(cast, document, who="rep"):
    def act():
        with tenant_context(cast.A.id):
            record("document.view", document.id, cast.people[who])

    return act


# ACTIVITY-01: the export says who did what, when, in Greek, for Excel, and is itself recorded ------------------------


def test_an_administrator_exports_what_happened_at_the_client_as_a_csv_for_excel(cast):
    version = report(cast.A, title="SYNTHETIC ΦΠΑ Σεπτεμβρίου")
    name = version.document.name
    assert (
        cast.client("rep").get(cast.page(cast.A, f"documents/{version.document_id}/download/")).status_code
        == 200
    )
    assert (
        cast.client("admin").get(cast.page(cast.A, f"documents/{version.document_id}/download/")).status_code
        == 200
    )
    assert cast.client("owner_a").get(cast.page(cast.A, f"numbers/{version.id}/")).status_code == 200
    send(cast, "owner_a", "SYNTHETIC words nobody else reads")
    due = (timezone.localdate() + timedelta(days=20)).isoformat()
    paid = post(
        cast,
        "admin",
        "office/obligations/create/",
        {"category": "vat", "amount": "120,00", "code": RF, "due_date": due},
    ).json()["id"]
    assert (
        post(cast, "owner_a", f"obligations/{paid}/action/", {"action": "submit", "revision": 1}).status_code
        == 200
    )
    asked = post(
        cast,
        "admin",
        "approvals/create/",
        {"approver": cast.owner_a.pk, "kind": "internal", "title": "SYNTHETIC", "description": "SYNTHETIC"},
    ).json()["id"]
    assert (
        post(
            cast, "owner_a", f"approvals/{asked}/decide/", {"decision": "rejected", "version": 1}
        ).status_code
        == 200
    )
    helper = cast.members[("helper", "A")].id
    assert post(cast, "owner_a", f"people/{helper}/rights/", {"rights": ["documents"]}).status_code == 200
    assert post(cast, "owner_a", f"devices/{cast.devices['rep'].id}/revoke/").status_code == 200

    first, last = timezone.localdate() - timedelta(days=90), timezone.localdate()
    response = export(
        cast, since=f"{first:%Y-%m-%d}", until=f"{last:%Y-%m-%d}"
    )  # as the page's form sends them
    assert response["Content-Type"] == "text/csv; charset=utf-8" and response["Cache-Control"] == "no-store"
    assert response["Content-Disposition"].startswith(
        f'attachment; filename="activity-{AFM["A"]}-{first}-{last}.csv"'
    )
    assert "filename*=UTF-8''" in response["Content-Disposition"]
    table = rows(response)
    office = "Γραφείο · " + cast.admin.email
    # Newest first: the export itself (the form's last day is whole), with its period, then the device locked, ...
    assert table[0][1:] == [
        office,
        "Εξαγωγή δραστηριότητας",
        f"Περίοδος {first:%d/%m/%Y} – {last:%d/%m/%Y}",
        "",
    ]
    assert table[1][1:] == [cast.owner_a.email, "Κλείδωμα συσκευής", cast.rep.email, "rep phone"]
    assert table[2][1:] == [cast.owner_a.email, "Αλλαγή δικαιωμάτων", cast.helper.email + " · έγγραφα", ""]
    assert all(TIME.fullmatch(row[0]) for row in table)
    # A report's file is named by the report's title, as the folder names it, not by its stored name.
    title = "SYNTHETIC ΦΠΑ Σεπτεμβρίου"
    assert [row[1:4] for row in lines(table, "Λήψη")] == [
        [office, "Λήψη", title],
        [cast.rep.email, "Λήψη", title],
    ]
    assert name not in str(table)
    assert lines(table, "Ανάγνωση")[0][1:4] == [cast.owner_a.email, "Ανάγνωση", "SYNTHETIC ΦΠΑ Σεπτεμβρίου"]
    assert lines(table, "Μήνυμα")[0][1:4] == [cast.owner_a.email, "Μήνυμα", "Μήνυμα προς το γραφείο"]
    assert lines(table, "Δήλωση πληρωμής")[0][1:4] == [cast.owner_a.email, "Δήλωση πληρωμής", "Πληρωμή · ΦΠΑ"]
    assert lines(table, "Απόρριψη έγκρισης")[0][1:4] == [
        cast.owner_a.email,
        "Απόρριψη έγκρισης",
        "Αίτημα έγκρισης",
    ]
    flat = "\n".join(";".join(row) for row in table)
    assert (
        "SYNTHETIC words" not in flat and RF not in flat and "120,00" not in flat
    )  # never what anyone wrote or owes
    with tenant_context(cast.A.id):
        done = AuditEvent.objects.get(event="activity.exported")
        assert done.actor == cast.admin and set(done.metadata) >= {"since", "until"}
        assert verify_chain()["valid"]


def test_the_time_is_the_one_the_chain_vouches_for(cast, monkeypatch):
    document = stored(cast.A, "SYNTHETIC-vouched.txt")
    when = timezone.now() - timedelta(days=10, hours=3)
    at(monkeypatch, when, viewed(cast, document))
    row = lines(rows(export(cast)), "Άνοιγμα")[0]
    assert row == [
        timezone.localtime(when).strftime("%d/%m/%Y %H:%M:%S"),
        cast.rep.email,
        "Άνοιγμα",
        "SYNTHETIC-vouched.txt",
        "",
    ]


# ACTIVITY-02: administrators only, of their own clients ----------------------------------------------------------


def test_only_the_offices_administrators_export_the_activity(cast):
    assert export(cast, "clerk", headers=JSON).status_code == 403
    assert export(cast, "owner_a", headers=JSON).status_code == 403
    assert export(cast, "owner_b", headers=JSON).status_code == 404
    assert export(cast, "admin2", headers=JSON).status_code == 404
    with tenant_context(cast.A.id):
        assert not AuditEvent.objects.filter(event="activity.exported").exists()
    page = cast.client("admin").get(cast.page(cast.A, "office/access/")).content.decode()
    assert "Εξαγωγή δραστηριότητας" in page and f'action="/b/{cast.A.id}/office/activity/"' in page
    today = timezone.localdate()
    assert f'value="{today - timedelta(days=90):%Y-%m-%d}"' in page and f'value="{today:%Y-%m-%d}"' in page
    assert (
        "Εξαγωγή δραστηριότητας"
        not in cast.client("clerk").get(cast.page(cast.A, "office/access/")).content.decode()
    )


# ACTIVITY-03: the last 90 days unless chosen, at most a year -----------------------------------------------------


def test_the_period_is_the_last_90_days_unless_chosen_and_at_most_a_year(cast, monkeypatch):
    now, today = timezone.now(), timezone.localdate()
    files = {days: stored(cast.A, f"SYNTHETIC-{days}-days.txt") for days in (400, 200, 100, 10)}
    for days, document in files.items():  # in the order of their times, as the chain records them
        at(monkeypatch, now - timedelta(days=days), viewed(cast, document))

    def shown(**period):
        return {row[3] for row in lines(rows(export(cast, **period)), "Άνοιγμα")}

    assert shown() == {"SYNTHETIC-10-days.txt"}
    assert shown(since=f"{today - timedelta(days=120):%Y-%m-%d}") == {
        "SYNTHETIC-10-days.txt",
        "SYNTHETIC-100-days.txt",
    }
    assert shown(
        since=f"{today - timedelta(days=250):%Y-%m-%d}", until=f"{today - timedelta(days=150):%Y-%m-%d}"
    ) == {"SYNTHETIC-200-days.txt"}
    a_year = (
        today.replace(year=today.year - 1)
        if (today.month, today.day) != (2, 29)
        else today - timedelta(days=365)
    )
    assert shown(since=f"{a_year:%Y-%m-%d}", until=f"{today:%Y-%m-%d}") == {
        "SYNTHETIC-10-days.txt",
        "SYNTHETIC-100-days.txt",
        "SYNTHETIC-200-days.txt",
    }
    with tenant_context(cast.A.id):
        recorded = AuditEvent.objects.filter(event="activity.exported").count()
    # The administrator's browser goes back to the card, with why and the days they chose (no back button in the app).
    long_ago = f"{today - timedelta(days=500):%Y-%m-%d}"
    too_long = export(cast, since=long_ago)
    assert too_long.status_code == 302
    assert (
        too_long["Location"]
        == f"/b/{cast.A.id}/office/access/?activity=period_too_long&since={long_ago}#activity"
    )
    card = cast.client("admin").get(too_long["Location"]).content.decode()
    assert '<p class="warning" role="alert">Έως ένα έτος σε κάθε εξαγωγή.</p>' in card
    assert f'value="{long_ago}"' in card and f'max="{today:%Y-%m-%d}"' in card
    no_such_day = export(cast, since="2026-02-30", until=f"{today:%Y-%m-%d}")
    assert (
        no_such_day["Location"]
        == f"/b/{cast.A.id}/office/access/?activity=invalid_period&until={today:%Y-%m-%d}#activity"
    )
    assert "η αρχή πριν από το τέλος" in cast.client("admin").get(no_such_day["Location"]).content.decode()
    assert (
        export(cast, headers=JSON, since=f"{today - timedelta(days=500):%Y-%m-%d}").json()["error"]
        == "period_too_long"
    )
    for period in (
        {"since": f"{today:%Y-%m-%d}", "until": f"{today - timedelta(days=5):%Y-%m-%d}"},
        {"since": "SYNTHETIC"},
        {"until": "2026-02-30"},
        {"since": "2026-09-01T10:00:00"},
    ):
        refused = export(cast, headers=JSON, **period)
        assert refused.status_code == 400 and refused.json()["error"] == "invalid_period", period
    with tenant_context(cast.A.id):
        assert (
            AuditEvent.objects.filter(event="activity.exported").count() == recorded
        )  # a refusal exports nothing


# ACTIVITY-04: each line by the reader's rights at the client, title and all ------------------------------------------


def test_each_line_follows_the_readers_rights_at_the_client(cast):
    payroll = report(cast.A, title="SYNTHETIC μισθοδοσία", right="payroll")
    reports = report(cast.A, title="SYNTHETIC ισολογισμός")
    for version in (payroll, reports):
        assert (
            cast.client("owner_a")
            .get(cast.page(cast.A, f"documents/{version.document_id}/download/"))
            .status_code
            == 200
        )
    assert post(cast, "owner_a", f"devices/{cast.devices['rep'].id}/revoke/").status_code == 200
    set_rights(cast, "admin", NO_PAYROLL)
    table = rows(export(cast))
    assert [row[3] for row in lines(table, "Λήψη")] == ["SYNTHETIC ισολογισμός"]
    assert "μισθοδοσία" not in "".join(";".join(row) for row in table) and payroll.document.name not in str(
        table
    )
    assert lines(table, "Κλείδωμα συσκευής")
    set_rights(cast, "admin", set(NO_PAYROLL) - {"people"})
    assert not lines(rows(export(cast)), "Κλείδωμα συσκευής")  # people and devices need the people right


def test_a_withdrawn_file_is_named_by_its_kind(cast):
    version = report(cast.A, title="SYNTHETIC withdrawn title")
    assert cast.client("rep").get(cast.page(cast.A, f"numbers/{version.id}/")).status_code == 200
    assert (
        cast.client("rep").get(cast.page(cast.A, f"documents/{version.document_id}/download/")).status_code
        == 200
    )
    with tenant_context(cast.A.id):
        Version.objects.filter(id=version.id).update(status="withdrawn", withdrawn_at=timezone.now())
        Document.objects.filter(id=version.document_id).update(withdrawn=True)
    table = rows(export(cast))
    assert lines(table, "Ανάγνωση")[0][3] == "Αναφορά που αποσύρθηκε"
    assert lines(table, "Λήψη")[0][3] == "Αρχείο που αποσύρθηκε"
    assert "SYNTHETIC withdrawn title" not in str(table) and version.document.name not in str(table)


@pytest.mark.parametrize(
    "value,shown",
    [
        ("=SUM(1)", "'=SUM(1)"),
        ("\n=SUM(1)", "'\n=SUM(1)"),
        ("  +1", "'  +1"),
        ("＝SUM(1)", "'＝SUM(1)"),
        ("＠x", "'＠x"),
        ("\tx", "'\tx"),
        ("-1", "'-1"),
        ("SYNTHETIC-1.pdf", "SYNTHETIC-1.pdf"),
        ("", ""),
    ],
)
def test_each_cell_a_spreadsheet_could_take_for_a_formula_is_marked_as_text(value, shown):
    """A line break before =, and the full-width forms, went out unmarked. That a spreadsheet then shows the
    marked cell as text is the escaping's promise; it is not run in Excel here."""
    assert activity._cell(value) == shown


def test_a_name_a_client_chose_is_marked_as_text_in_the_csv(cast):
    document = stored(cast.A, "=SYNTHETIC(1).txt")
    viewed(cast, document)()
    Device.objects.filter(id=cast.devices["rep"].id).update(label="@SYNTHETIC phone")
    assert post(cast, "owner_a", f"devices/{cast.devices['rep'].id}/revoke/").status_code == 200
    table = rows(export(cast))
    assert lines(table, "Άνοιγμα")[0][3] == "'=SYNTHETIC(1).txt"
    assert lines(table, "Κλείδωμα συσκευής")[0][4] == "'@SYNTHETIC phone"


# ACTIVITY-05: a long period leaves a part at a time, each through the release gate
# -------------------------------------


def test_the_export_leaves_a_part_at_a_time_and_stops_when_access_changes(cast, monkeypatch):
    monkeypatch.setattr(activity, "PAGE", 2)
    documents = [stored(cast.A, f"SYNTHETIC-{number}.txt") for number in range(5)]
    for document in documents:
        viewed(cast, document)()
    response = export(cast)
    parts = list(response.streaming_content)
    assert len(parts) >= 4  # the headers, then two events at a time
    table = list(csv.reader(io.StringIO(b"".join(parts).decode("utf-8")[1:]), delimiter=";"))[1:]
    assert [row[3] for row in lines(table, "Άνοιγμα")] == [
        f"SYNTHETIC-{number}.txt" for number in reversed(range(5))
    ]
    stopped = export(cast).streaming_content
    next(stopped), next(stopped)  # the headers and the first part
    with tenant_context(cast.A.id):  # the administrator's device is locked at this client meanwhile
        Device.objects.filter(id=cast.devices["admin"].id).update(revoked_at=timezone.now())
    with pytest.raises(DomainError):
        next(stopped)


def test_a_revocation_while_a_part_or_an_answer_is_built_stops_it_leaving(cast, monkeypatch):
    """The gate read the key, device and rights before a part was built, and a revocation that took another
    lock (the firm's, or another client's) could commit while it was built and still let it out."""
    from apps.businesses.models import OfficeKey

    viewed(cast, stored(cast.A, "SYNTHETIC-built.txt"))()
    built = activity.lines

    def revoking(user, member, events):
        Device.objects.filter(id=cast.devices["admin"].id).update(
            revoked_at=timezone.now()
        )  # from another business
        return built(user, member, events)

    monkeypatch.setattr(activity, "lines", revoking)
    stream = export(cast).streaming_content
    next(stream)  # the headers
    with pytest.raises(DomainError):
        next(stream)
    item, secret = key(cast, ["activity:read"])

    def revoking_key(user, member, events):
        OfficeKey.objects.filter(id=item.id).update(revoked_at=timezone.now())
        return built(user, member, events)

    monkeypatch.setattr(activity, "lines", revoking_key)
    refused = api(secret).get(f"/api/office/clients/{AFM['A']}/activity/")
    assert refused.status_code == 401 and refused.json()["error"] == "office_key_refused"
    # The same while a part is written out as CSV, after its lines were read.
    monkeypatch.setattr(activity, "lines", built)
    written, done = activity.csv_rows, []

    def revoking_late(lines, header=False):
        if not header:
            Device.objects.filter(id=cast.devices["admin"].id).update(revoked_at=timezone.now())
            done.append(True)
        return written(lines, header=header)

    Device.objects.filter(id=cast.devices["admin"].id).update(revoked_at=None)
    monkeypatch.setattr(activity, "csv_rows", revoking_late)
    stream = export(cast).streaming_content
    next(stream)  # the headers
    with pytest.raises(DomainError):
        next(stream)
    assert done


# ACTIVITY-06: the agent reads it with activity:read, off unless ticked --------------------------------------------


def test_activity_read_is_off_unless_an_administrator_ticks_it(cast):
    page = cast.client("admin").get("/office/settings/").content.decode()
    assert 'value="activity:read">' in page and 'value="clients:read" checked>' in page
    made = cast.client("admin").post(
        "/office/keys/",
        {"name": "SYNTHETIC", "scopes": ["clients:read", "content:read"], "days": "30"},
        content_type="application/json",
        headers=JSON,
    )
    assert made.status_code == 201
    for path in ("activity", "security"):
        refused = api(made.json()["secret"]).get(f"/api/office/clients/{AFM['A']}/{path}/")
        assert refused.status_code == 403 and refused.json()["error"] == "office_key_scope"


def test_a_key_reads_the_activity_page_by_page_and_each_read_is_recorded(cast, monkeypatch):
    item, secret = key(cast, ["activity:read", "content:read"])
    version = report(cast.A, title="SYNTHETIC report for the agent")
    assert api(secret).get(f"/api/office/clients/{AFM['A']}/files/{version.document_id}/").status_code == 200
    for number in range(4):
        viewed(cast, stored(cast.A, f"SYNTHETIC-agent-{number}.txt"))()
    monkeypatch.setattr(office_api, "ACTIVITY_PAGE", 2)
    seen, before, calls = [], None, 0
    while True:
        answer = api(secret).get(
            f"/api/office/clients/{AFM['A']}/activity/", {"before": before} if before else {}
        )
        assert answer.status_code == 200, answer.content
        seen += answer.json()["events"]
        calls += 1
        before = answer.json()["next"]
        if before is None:
            break
    assert calls >= 3 and [line["at"] for line in seen] == sorted((line["at"] for line in seen), reverse=True)
    assert [line["what"] for line in seen if line["event"] == "document.view"] == [
        f"SYNTHETIC-agent-{number}.txt" for number in reversed(range(4))
    ]
    download = next(line for line in seen if line["event"] == "document.download")
    assert download["who"] == "Βοηθός γραφείου" and download["action"] == "Λήψη"
    assert "@agent.invalid" not in str(seen)
    with tenant_context(cast.A.id):
        reads = AuditEvent.objects.filter(event="api.activity_read", actor=assistant(cast).person)
        assert reads.count() == calls and all(e.metadata["office_key_id"] == str(item.id) for e in reads)
    for query, code in (
        ({"since": "SYNTHETIC"}, "invalid_period"),
        ({"before": "SYNTHETIC"}, "invalid_cursor"),
        ({"since": "2024-01-01"}, "period_too_long"),
        ({"until": "9999-12-31"}, "invalid_period"),
        ({"until": "0001-01-01"}, "invalid_period"),  # Past the calendar's ends, a 500
        ({"since": "9999-01-01", "until": "9999-01-02"}, "invalid_period"),
    ):
        refused = api(secret).get(f"/api/office/clients/{AFM['A']}/activity/", query)
        assert refused.status_code == 400 and refused.json()["error"] == code, query
    # A cursor far past the chain's end starts at its end, in a few queries, not 5 * 10**14.
    with CaptureQueriesContext(connection) as queries:
        far = api(secret).get(f"/api/office/clients/{AFM['A']}/activity/", {"before": "9" * 18})
    assert far.status_code == 200 and far.json()["events"] and len(queries) < 60
    assert (
        api(secret).get(f"/api/office/clients/{AFM['C']}/activity/").status_code == 404
    )  # another office's client


def test_the_security_call_gives_device_and_people_changes_alone(cast):
    item, secret = key(cast, ["activity:read"])
    version = report(cast.A)
    assert (
        cast.client("rep").get(cast.page(cast.A, f"documents/{version.document_id}/download/")).status_code
        == 200
    )
    helper = cast.members[("helper", "A")].id
    assert post(cast, "owner_a", f"people/{helper}/rights/", {"rights": ["documents"]}).status_code == 200
    assert (
        post(cast, "owner_a", f"people/{helper}/rights/", {"rights": [], "revoke": True}).status_code == 200
    )
    assert post(cast, "owner_a", f"devices/{cast.devices['rep'].id}/revoke/").status_code == 200
    answer = api(secret).get(f"/api/office/clients/{AFM['A']}/security/")
    assert answer.status_code == 200, answer.content
    events = answer.json()["events"]
    assert {line["event"] for line in events} <= set(activity.SECURITY)
    assert [(line["action"], line["what"], line["device"]) for line in events[:3]] == [
        ("Κλείδωμα συσκευής", cast.rep.email, "rep phone"),
        ("Αφαίρεση προσώπου", cast.helper.email, None),
        ("Αλλαγή δικαιωμάτων", cast.helper.email + " · έγγραφα", None),
    ]
    with tenant_context(cast.A.id):
        assert AuditEvent.objects.filter(
            event="api.security_read", metadata__office_key_id=str(item.id)
        ).exists()
        # The assistant's rights at the client, narrowed by an administrator, narrow what the key reads.
        Membership.objects.filter(person=assistant(cast).person).update(rights=["messages"])
    assert api(secret).get(f"/api/office/clients/{AFM['A']}/security/").json()["events"] == []
    taken = cast.client("admin").post(
        "/office/assignments/",
        {"staff_id": str(assistant(cast).id), "business_id": str(cast.A.id), "revoke": True},
        content_type="application/json",
        headers=JSON,
    )
    assert taken.status_code == 200, taken.content
    assert api(secret).get(f"/api/office/clients/{AFM['A']}/security/").status_code == 404


# ACTIVITY-07: the agent connector offers both ---------------------------------------------------------------------


def test_the_agent_reads_activity_and_security_changes_through_the_connector(cast):
    agent = connector(key(cast, ["activity:read"])[1])
    assert {"client_activity", "security_events"} <= set(office_mcp.HANDLERS)
    assert post(cast, "owner_a", f"devices/{cast.devices['rep'].id}/revoke/").status_code == 200
    changes, failed = call(agent, "security_events", {"afm": AFM["A"]})
    assert not failed and changes["events"][0]["device"] == "rep phone"
    since = f"{timezone.localdate() - timedelta(days=30):%Y-%m-%d}"
    everything, failed = call(agent, "client_activity", {"afm": AFM["A"], "since": since})
    assert not failed and any(line["event"] == "device.revoked" for line in everything["events"])
    text, failed = call(agent, "client_activity", {"afm": AFM["A"], "before": "SYNTHETIC"})
    assert failed and "before" in text
    text, failed = call(agent, "client_activity", {"afm": AFM["A"], "since": "2020-01-01"})
    assert failed and "Έως ένα έτος" in text
    text, failed = call(connector(key(cast, ["clients:read"])[1]), "security_events", {"afm": AFM["A"]})
    assert failed and "office_key_scope" in text


# ACTIVITY-08: every download, the AI's replies, the deadline's steps and the office's access, as they happened -----


def test_a_zip_of_chosen_files_is_a_line_for_each_file_by_the_readers_rights(cast):
    payroll = report(cast.A, title="SYNTHETIC μισθοδοσία", right="payroll")
    reports = report(cast.A, title="SYNTHETIC ισολογισμός")
    chosen = [str(payroll.document_id), str(reports.document_id)]
    assert (
        post(cast, "owner_a", "documents/bank-pack/", {"ids": chosen}).status_code == 200
    )  # «Λήψη όλων (ZIP)»
    assert {(row[1], row[3]) for row in lines(rows(export(cast)), "Λήψη (ZIP)")} == {
        (cast.owner_a.email, "SYNTHETIC μισθοδοσία"),
        (cast.owner_a.email, "SYNTHETIC ισολογισμός"),
    }
    set_rights(cast, "admin", NO_PAYROLL)
    table = rows(export(cast))
    assert [row[3] for row in lines(table, "Λήψη (ZIP)")] == ["SYNTHETIC ισολογισμός"]
    assert "μισθοδοσία" not in str(table) and payroll.document.name not in str(table)


def test_a_zip_download_is_in_the_owners_access_history_file_by_file(cast):
    """«Ιστορικό πρόσβασης» told the owner to look there for access they do not know, and a
    ZIP of thirty files left no line in it. Each file is a line, by the reader's rights."""
    from apps.audit.history import access_history

    payroll = report(cast.A, title="SYNTHETIC μισθοδοσία", right="payroll", name="SYNTHETIC-payroll.txt")
    balance = report(cast.A, title="SYNTHETIC ισολογισμός", name="SYNTHETIC-balance.txt", period="2026-08")
    chosen = [str(payroll.document_id), str(balance.document_id)]
    assert post(cast, "admin", "documents/bank-pack/", {"ids": chosen}).status_code == 200

    def zipped(label):
        with tenant_context(cast.A.id):
            history = access_history(getattr(cast, label), cast.members[(label, "A")])
        return {(line["who"], line["what"]) for line in history if line["action"] == "Λήψη (ZIP)"}

    office = "Γραφείο · " + cast.admin.email
    assert zipped("owner_a") == {(office, "SYNTHETIC-payroll.txt"), (office, "SYNTHETIC-balance.txt")}
    shown = cast.client("owner_a").get(cast.page(cast.A, "people/")).content.decode()
    assert "Λήψη (ZIP)" in shown and "SYNTHETIC-balance.txt" in shown
    set_rights(cast, "owner_a", NO_PAYROLL)
    assert zipped("owner_a") == {(office, "SYNTHETIC-balance.txt")}


def test_an_automatic_reply_of_the_ai_is_in_the_record_without_its_words(cast, monkeypatch):
    assert (
        post(
            cast, "admin", "office/knowledge/", {"title": "SYNTHETIC", "body": "SYNTHETIC answer"}
        ).status_code
        == 201
    )
    with tenant_context(cast.A.id):
        AutoAnswerTopic.objects.create(name="SYNTHETIC topic", enabled=True, rights=["messages"])
    send(cast, "owner_a", "SYNTHETIC question the AI answers")
    model = Model(
        text=lambda data: {
            "text": "SYNTHETIC automatic words",
            "sources": [data["sources"][0]["id"]],
            "topic": "SYNTHETIC topic",
            "requires_accountant": False,
        }
    )
    run_worker(cast.worker_token, cast.A, ["draft_reply"], model, monkeypatch)
    assert not model.failures and model.calls
    with tenant_context(cast.A.id):
        assert AuditEvent.objects.get(event="draft.sent").metadata["automatic"] is True
    table = rows(export(cast))
    assert lines(table, "Μήνυμα")[0][1:4] == ["Αυτόματη απάντηση από AI", "Μήνυμα", "Μήνυμα του γραφείου"]
    assert lines(table, "Μήνυμα")[1][1:4] == [cast.owner_a.email, "Μήνυμα", "Μήνυμα προς το γραφείο"]
    assert "SYNTHETIC automatic words" not in str(table) and "SYNTHETIC question" not in str(table)
    set_rights(cast, "admin", set(NO_PAYROLL) - {"messages"})
    assert not lines(rows(export(cast)), "Μήνυμα")


def test_a_deadline_reads_as_its_steps_and_the_offices_verification_is_there(cast):
    due = (timezone.localdate() + timedelta(days=20)).isoformat()
    paid = post(
        cast,
        "admin",
        "office/obligations/create/",
        {"category": "vat", "amount": "120,00", "code": RF, "due_date": due},
    ).json()["id"]
    asked = post(
        cast,
        "admin",
        "office/obligations/create/",
        {
            "title": "SYNTHETIC title",
            "due_at": (timezone.now() + timedelta(days=7)).isoformat(),
            "action_text": "SYNTHETIC instructions",
        },
    ).json()["id"]
    assert (
        post(cast, "owner_a", f"obligations/{paid}/action/", {"action": "submit", "revision": 1}).status_code
        == 200
    )
    assert (
        post(cast, "admin", f"obligations/{asked}/action/", {"action": "submit", "revision": 1}).status_code
        == 200
    )
    assert (
        post(
            cast,
            "admin",
            f"obligations/{paid}/action/",
            {"action": "complete", "revision": 1, "note": "SYNTHETIC credited"},
        ).status_code
        == 200
    )
    assert (
        post(
            cast,
            "admin",
            f"obligations/{asked}/action/",
            {"action": "reopen", "revision": 1, "note": "SYNTHETIC still needed"},
        ).status_code
        == 200
    )
    office = "Γραφείο · " + cast.admin.email
    table = [row[1:4] for row in rows(export(cast)) if row[3] in ("Πληρωμή · ΦΠΑ", "Προθεσμία")]
    assert table == [
        [office, "Χρειάζονται ακόμη στοιχεία", "Προθεσμία"],
        [office, "Επαλήθευση από το γραφείο", "Πληρωμή · ΦΠΑ"],
        [office, "Αποστολή στοιχείων", "Προθεσμία"],
        [cast.owner_a.email, "Δήλωση πληρωμής", "Πληρωμή · ΦΠΑ"],
    ]
    assert "SYNTHETIC still needed" not in str(table) and "SYNTHETIC credited" not in str(table)


def test_the_offices_access_and_the_security_switches_are_security_changes(cast):
    secret = key(cast, ["activity:read"])[1]
    clerk = FirmStaff.objects.get(person=cast.clerk)

    def assign(**data):
        done = cast.client("admin").post(
            "/office/assignments/",
            {"staff_id": str(clerk.id), "business_id": str(cast.A.id), **data},
            content_type="application/json",
            headers=JSON,
        )
        assert done.status_code in (200, 201), done.content

    assign(
        rights=["messages", "documents"]
    )  # «Αποθήκευση» on the «Πρόσβαση γραφείου» card: the clerk's rights narrowed
    assign(revoke=True)
    assign(rights=["documents"])  # given again
    assert post(cast, "admin", "office/admin/security/", {"downloads_paused": False}).status_code == 200
    answer = api(secret).get(f"/api/office/clients/{AFM['A']}/security/")
    assert answer.status_code == 200, answer.content
    office = "Γραφείο · " + cast.clerk.email
    assert [(line["event"], line["action"], line["what"]) for line in answer.json()["events"][:4]] == [
        ("security.changed", "Αλλαγή ρυθμίσεων ασφαλείας", "Ρυθμίσεις ασφαλείας"),
        ("office.assigned", "Ανάθεση στο γραφείο", office + " · έγγραφα"),
        ("office.unassigned", "Αφαίρεση πρόσβασης του γραφείου", office),
        ("office.assigned", "Αλλαγή δικαιωμάτων γραφείου", office + " · έγγραφα, μηνύματα"),
    ]


def test_an_approval_between_the_clients_own_people_stays_out_of_the_offices_record(cast):
    """As on the office's pages: what the client's people ask of each other, and how and when they decided it,
    stays theirs; what the office asked is in its record."""
    between = post(
        cast,
        "owner_a",
        "approvals/create/",
        {"approver": cast.rep.pk, "kind": "internal", "title": "SYNTHETIC between partners"},
    ).json()["id"]
    assert (
        post(cast, "rep", f"approvals/{between}/decide/", {"decision": "rejected", "version": 1}).status_code
        == 200
    )
    asked = post(
        cast,
        "admin",
        "approvals/create/",
        {
            "kind": "office_prepared",
            "title": "SYNTHETIC asked by the office",
            "approver": str(cast.owner_a.pk),
            "description": "",
            "document_id": "",
            "authority": "",
            "period": "2026-09",
        },
    ).json()["id"]
    assert (
        post(
            cast, "owner_a", f"approvals/{asked}/decide/", {"decision": "approved", "version": 1}
        ).status_code
        == 200
    )
    table = rows(export(cast))
    assert [row[1:4] for row in table if row[3] == "Αίτημα έγκρισης"] == [
        [cast.owner_a.email, "Έγκριση", "Αίτημα έγκρισης"]
    ]
    assert not lines(table, "Απόρριψη έγκρισης")
    events = (
        api(key(cast, ["activity:read"])[1]).get(f"/api/office/clients/{AFM['A']}/activity/").json()["events"]
    )
    assert [(line["who"], line["action"]) for line in events if line["event"].startswith("approval.")] == [
        (cast.owner_a.email, "Έγκριση")
    ]


# ACTIVITY-09: a year is counted in days, and a read looks at the chain only back to the period's start ---------------


def test_a_whole_year_holds_a_leap_day_and_a_change_of_the_clocks(cast):
    secret = key(cast, ["activity:read"])[1]

    def asked(since, until):
        return api(secret).get(f"/api/office/clients/{AFM['A']}/activity/", {"since": since, "until": until})

    # Athens is on summer time on 30/10/2027 and on winter time at the end of 30/10/2028, with 29/02/2028 between.
    answer = asked("2027-10-30", "2028-10-30")
    assert answer.status_code == 200, answer.content
    assert (answer.json()["since"], answer.json()["until"]) == (
        "2027-10-30T00:00:00+03:00",
        "2028-10-31T00:00:00+02:00",
    )
    assert asked("2027-10-30", "2028-10-31").json()["error"] == "period_too_long"
    assert asked("2028-02-29", "2029-02-28").status_code == 200
    assert asked("2028-02-29", "2029-03-01").json()["error"] == "period_too_long"


def test_a_read_looks_at_the_chain_only_back_to_the_periods_start(cast, monkeypatch):
    secret = key(cast, ["activity:read"])[1]
    old, recent = stored(cast.A, "SYNTHETIC-old.txt"), stored(cast.A, "SYNTHETIC-recent.txt")
    at(monkeypatch, timezone.now() - timedelta(days=200), *[viewed(cast, old)] * 60)
    at(monkeypatch, timezone.now() - timedelta(days=1), viewed(cast, recent))
    monkeypatch.setattr(activity, "STEP", 5)
    for path in ("security", "activity"):
        with CaptureQueriesContext(connection) as queries:
            answer = api(secret).get(f"/api/office/clients/{AFM['A']}/{path}/")
        assert answer.status_code == 200, answer.content
        chain = [query for query in queries.captured_queries if "audit_auditevent" in query["sql"]]
        assert len(chain) <= 6, [query["sql"][:120] for query in chain]  # not the 60 old views, 5 at a time
    assert [line["what"] for line in answer.json()["events"] if line["event"] == "document.view"] == [
        "SYNTHETIC-recent.txt"
    ]
