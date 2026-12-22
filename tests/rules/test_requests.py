"""REQUESTS: documents the office asks a client for («Τι χρειάζεται το γραφείο»). The office names each document on a
line, from the client's page or for many clients through its API and agent connector; the client's people with the
tasks right are told once and answer each line on their first page, with files or «Δεν υπάρχει», and whoever asked is
told of the answers; with a due date they are reminded on the office's days, never after it, and the office is told
once of what is still missing then. Synthetic data only."""

import io
import json
import re
import uuid
from datetime import timedelta
from pathlib import Path
import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import ProgrammingError, connection, transaction
from django.utils import timezone
from apps.audit.models import AuditEvent
from apps.audit.services import lock_audit_chain
from apps.businesses.models import FirmStaff
from apps.documents.models import Document
from apps.notifications.models import Notification
from apps.notifications.services import should_cancel
from apps.obligations import document_requests
from apps.obligations.document_requests import LAPSED_NOTICE, REQUEST_NOTICE
from apps.obligations.models import DocumentRequest, RequestLine
from apps.obligations.services import reminders
from core.digest import refresh
from core.tenancy import tenant_context
from tests.conftest import MALWARE_MARKER
from tests.rules.test_deadlines import at, athens
from tests.rules.test_office_api import api, batch, key
from tests.rules.test_office_mcp import call, connector
from tests.rules.test_numbers import its_day
from tests.support import acts
from tests.support.acts import flags, page, set_rights
from tests.support.ceremony import JSON
from tests.support.content import pdf
from tests.support.world import AFM

BANK = "SYNTHETIC Κίνηση λογαριασμού, Σεπτέμβριος 2026"
INVOICES = "SYNTHETIC Τιμολόγια αγορών"
# An automation's own name for a request, kept out of the dicts below so that Gitleaks does not take it for a key.
BANK_REQUEST = "SYNTHETIC-bank-2026-09"


def ask(cast, who="admin", **data):
    """A request from the client's page, as its «+ Αίτημα εγγράφων» form sends it: one document on each line."""
    response = post(
        cast,
        who,
        "office/requests/",
        {
            "lines": f"{BANK}\n\n{INVOICES}\n",
            "period": "2026-09",
            "note": "SYNTHETIC όλους τους λογαριασμούς",
            **data,
        },
    )
    assert response.status_code == 201, response.content
    return response.json()


def asked(cast, due_date=None, lines=(BANK,), **data):
    """A request made directly, at the moment the test's clock says (pages need a fresh sign-in)."""
    with tenant_context(cast.A.id):
        lock_audit_chain()
        fields = {"lines": list(lines), **({"due_date": due_date} if due_date else {}), **data}
        item, made, _new = document_requests.ask(fields, cast.admin)
    return item, made


def notices(cast, prefix, channel="inapp"):
    with tenant_context(cast.A.id):
        return list(
            Notification.objects.filter(event_key__startswith=prefix, channel=channel)
            .select_related("recipient")
            .order_by("created_at")
        )


def line_of(cast, line_id):
    with tenant_context(cast.A.id):
        return RequestLine.objects.get(id=line_id)


def revision_of(cast, line_id, business=None):
    with tenant_context((business or cast.A).id):
        return RequestLine.objects.filter(id=line_id).values_list("revision", flat=True).first()


def mark_of(cast, line_id, business=None):
    """What the office's page and API carry of a line: its revision and the ends of its files' checks."""
    with tenant_context((business or cast.A).id):
        found = RequestLine.objects.filter(id=line_id).first()
        return document_requests.mark(found) if found else None


def row_of(html, line_id):
    """One line's row on the office's page of the client."""
    return html.split(f'id="request-{line_id}"', 1)[1].split('id="request-', 1)[0]


def post(cast, who, path, data=None, business=None):
    """As the pages send it: an answer or a close of a line carries the line as shown (the client's forms its
    revision, the office's its mark), unless the test gives one; None leaves it out."""
    data = dict(data or {})
    line = re.search(r"requests/([0-9a-f-]{36})/(?:missing/)?$", path)
    if line and "revision" not in data:
        shown = mark_of if path.startswith("office/") else revision_of
        data["revision"] = shown(cast, line.group(1), business)
    return acts.post(cast, who, path, {k: v for k, v in data.items() if v is not None}, business)


def upload(cast, who, line_id, name="bank.pdf", raw=None, more=(), revision=""):
    files = [
        SimpleUploadedFile(name, raw or pdf(), content_type="application/pdf"),
        *(
            SimpleUploadedFile(other, pdf((f"SYNTHETIC {other}",)), content_type="application/pdf")
            for other in more
        ),
    ]
    data = {"file": files, "revision": revision_of(cast, line_id) if revision == "" else revision}
    return cast.client(who).post(
        cast.page(cast.A, f"requests/{line_id}/files/"),
        {k: v for k, v in data.items() if v is not None},
        headers=JSON,
    )


def sweep(cast):
    """The sweep's two steps for requests: the deadlines' reminder pass (only while the client is not read-only), then
    what reaches the office and what leaves by time (document_requests.lapse, always). Returns the reminders made."""
    with tenant_context(cast.A.id):
        lock_audit_chain()
        made = reminders()
        document_requests.lapse(timezone.now())
    return made


# REQUESTS-01: the office asks, the client's people with the tasks right are told once ------------------------------


def test_a_request_nobody_at_the_client_can_be_told_of_does_not_say_they_were(cast):
    """Before anyone there activated (or with no one holding the tasks right) the office read «ο πελάτης
    ειδοποιήθηκε»."""
    from apps.businesses.models import Membership
    from core.policy import OFFICE

    with tenant_context(cast.A.id):
        for member in Membership.objects.exclude(role__in=OFFICE):
            member.rights = [right for right in member.rights if right != "tasks"]
            member.save(update_fields=["rights"])
    made = ask(cast)
    assert made["message"].startswith("Το αίτημα καταχωρίστηκε. Δεν ειδοποιήθηκε κανείς ακόμη")
    assert not notices(cast, f"request-created:{made['id']}")


def test_the_office_asks_and_each_person_with_the_tasks_right_is_told_once(cast):
    made = ask(cast)
    assert made["message"] == "Το αίτημα στάλθηκε και ο πελάτης ειδοποιήθηκε." and len(made["lines"]) == 2
    told = notices(cast, f"request-created:{made['id']}")
    # The owner and the representative hold the tasks right; the helper does not, and the office is never told.
    assert sorted(n.recipient_id for n in told) == sorted([cast.owner_a.pk, cast.people["rep"].pk])
    assert {n.action_text for n in told} == {REQUEST_NOTICE}
    assert REQUEST_NOTICE == "Το γραφείο χρειάζεται κάποια έγγραφα από εσάς. Δείτε ποια στον χώρο σας."
    assert all(
        "SYNTHETIC" not in n.action_text and "http" not in n.path for n in notices(cast, "request", "email")
    )
    # The notice opens the first page's calendar on the day the request stands on: today, without a date.
    assert {n.path for n in told} == {cast.page(cast.A, f"?day={timezone.localdate():%Y-%m-%d}#calendar")}
    shown = page(cast, "owner_a", "").content.decode()
    assert "Έγγραφο που ζήτησε το γραφείο" in shown and BANK in shown and INVOICES in shown
    assert (
        "Σεπτέμβριος 2026" in shown
        and "SYNTHETIC όλους τους λογαριασμούς" in shown
        and "Δεν υπάρχει" in shown
    )
    assert BANK not in page(cast, "helper", "").content.decode()
    with tenant_context(cast.A.id):  # the page the notice leads to reads it
        opened = dict(
            Notification.objects.filter(id__in=[n.id for n in told]).values_list("recipient_id", "opened_at")
        )
    assert opened[cast.owner_a.pk] is not None and opened[cast.people["rep"].pk] is None
    office = page(cast, "clerk", "office/asked/").content.decode()
    assert BANK in office and "Περιμένει τον πελάτη" in office and "Κλείσιμο" in office


def test_the_form_sent_again_after_a_lost_answer_is_the_same_request(cast):
    """The form had no reference of its own, so «Αποστολή» pressed again after a lost answer asked twice and
    told the client twice. The page's reference (data-once) names it; a new form is a new request."""
    first = ask(cast, client_reference="SYNTHETIC-form-1")
    again = ask(cast, client_reference="SYNTHETIC-form-1")
    other = ask(cast, client_reference="SYNTHETIC-form-2")
    assert (again["id"], again["lines"]) == (first["id"], first["lines"]) and other["id"] != first["id"]
    assert (
        len(notices(cast, f"request-created:{first['id']}")) == 2
    )  # the owner and the representative, once each
    shown = page(cast, "admin", "office/asked/").content.decode()
    assert f'action="/b/{cast.A.id}/office/requests/" data-async data-once' in shown


def test_a_request_is_refused_whole_when_a_line_or_a_field_is_wrong(cast):
    for data, error in [
        ({"lines": ""}, "lines_required"),
        ({"lines": {"SYNTHETIC": 1}}, "lines_required"),
        ({"lines": "x" * 181}, "line_too_long"),
        ({"lines": "\n".join(["SYNTHETIC"] * 31)}, "lines_required"),
        ({"lines": BANK, "period": "Σεπτέμβριος"}, "invalid_period"),
        (
            {"lines": BANK, "due_date": (timezone.localdate() - timedelta(days=1)).isoformat()},
            "due_date_passed",
        ),
        ({"lines": BANK, "due_date": ["SYNTHETIC"]}, "invalid_request"),
        ({"lines": BANK, "note": "x" * 501}, "note_too_long"),
    ]:
        refused = post(cast, "admin", "office/requests/", data)
        assert refused.status_code == 400 and refused.json()["error"] == error, (data, refused.content)
    assert post(cast, "owner_a", "office/requests/", {"lines": BANK}).status_code == 403  # the office asks
    with tenant_context(cast.A.id):
        assert not DocumentRequest.objects.exists() and not Notification.objects.exists()


# REQUESTS-02: the client answers each line, with files or «Δεν υπάρχει» -------------------------------------------


def test_the_client_sends_files_for_a_line_and_the_office_sees_them_to_close(cast, jobs):
    bank, invoices = ask(cast)["lines"]
    sent = upload(cast, "owner_a", bank)
    assert sent.status_code == 201, sent.content
    assert sent.json()["message"] == "Το αρχείο στάλθηκε στο γραφείο. Ελέγχεται για ιούς πριν το ανοίξει."
    again = upload(cast, "owner_a", bank)  # the same file again, after a lost answer: the one already there
    assert again.status_code == 200 and "ήδη" in again.json()["message"]
    # Until its virus check ends it is nobody's move: «Ελέγχεται», and not yet counted for the office to close.
    assert "απαντήθηκε" not in page(cast, "admin", "office/").content.decode()
    checking = page(cast, "admin", "office/asked/").content.decode()
    assert "</svg>Ελέγχεται</span>" in checking and "</svg>Στάλθηκε</span>" not in checking
    assert "</svg>Ελέγχεται</span>" in page(cast, "owner_a", "").content.decode()
    jobs.run("scan_document")
    line = line_of(cast, bank)
    with tenant_context(cast.A.id):
        files = list(Document.objects.filter(id__in=line.document_ids))
    assert line.status == "sent" and len(files) == 1 and files[0].source == "client"
    assert files[0].uploaded_by_id == cast.owner_a.pk
    assert (
        "1 έγγραφο απαντήθηκε" in page(cast, "admin", "office/").content.decode()
    )  # what waits for the office
    office = page(cast, "admin", "office/asked/").content.decode()
    assert "bank.pdf" in office and "Στάλθηκε" in office
    assert "bank.pdf" in page(cast, "owner_a", "").content.decode()
    # A co-worker reads that a file went, not which: a client's upload is its sender's until the office has it.
    rep = page(cast, "rep", "").content.decode()
    assert "1 αρχείο στάλθηκε από άλλον της επιχείρησης" in rep and "bank.pdf" not in rep
    set_rights(
        cast, "clerk", ["messages", "tasks"]
    )  # the office without the documents right: how many, not which
    clerk = page(cast, "clerk", "office/asked/").content.decode()
    assert "1 αρχείο" in clerk and "bank.pdf" not in clerk
    assert upload(cast, "helper", invoices).status_code == 404  # no tasks right: no requests
    refused = upload(cast, "admin", invoices)
    assert refused.status_code == 403 and refused.json()["error"] == "requests_answered_by_client"
    assert line_of(cast, invoices).status == "open"


def test_the_client_says_a_document_does_not_exist_with_a_note(cast):
    bank, invoices = ask(cast)["lines"]
    said = post(cast, "rep", f"requests/{invoices}/missing/", {"note": "SYNTHETIC δεν είχαμε αγορές"})
    assert (
        said.status_code == 200
        and said.json()["message"] == "Καταγράφηκε ότι δεν υπάρχει. Το γραφείο θα το δει."
    )
    again = post(cast, "rep", f"requests/{invoices}/missing/", {"note": "SYNTHETIC δεν είχαμε αγορές"})
    assert again.status_code == 200  # the same answer again
    line = line_of(cast, invoices)
    assert line.status == "missing" and line.answered_by_id == cast.people["rep"].pk
    office = page(cast, "admin", "office/asked/").content.decode()
    assert "Ο πελάτης: SYNTHETIC δεν είχαμε αγορές" in office and "Δεν υπάρχει" in office
    # Each reads whose words they are: a co-worker's note is not «Η σημείωσή σας».
    assert "Η σημείωσή σας: SYNTHETIC δεν είχαμε αγορές" in page(cast, "rep", "").content.decode()
    owner = page(cast, "owner_a", "").content.decode()
    assert (
        "Σημείωση από άλλον της επιχείρησης: SYNTHETIC δεν είχαμε αγορές" in owner
        and "Η σημείωσή σας" not in owner
    )
    assert upload(cast, "owner_a", bank).status_code == 201
    answered = post(cast, "owner_a", f"requests/{bank}/missing/", {})
    assert answered.status_code == 409 and answered.json()["error"] == "request_answered"
    long = post(cast, "owner_a", f"requests/{invoices}/missing/", {"note": "x" * 501})
    assert long.status_code == 400 and long.json()["error"] == "note_too_long"
    assert post(cast, "admin", f"requests/{bank}/missing/", {}).status_code == 403


def test_the_office_closes_a_line_and_opens_it_again(cast):
    bank, invoices = ask(cast)["lines"]
    assert post(cast, "owner_a", f"office/requests/{bank}/", {"action": "close"}).status_code == 403
    # «Κλείσιμο» is of an answer. Nobody answered this line: the office says it needs the document no longer.
    unanswered = post(cast, "clerk", f"office/requests/{bank}/", {"action": "close"})
    assert (unanswered.status_code, unanswered.json()["error"]) == (409, "nothing_received")
    closed = post(cast, "clerk", f"office/requests/{bank}/", {"action": "drop"})
    assert closed.status_code == 200 and closed.json()["closed_as"] == "dropped"
    assert closed.json()["message"] == "Το έγγραφο έκλεισε: το γραφείο δεν το χρειάζεται πια."
    assert post(cast, "clerk", f"office/requests/{bank}/", {"action": "drop"}).json()["status"] == "closed"
    assert BANK not in page(cast, "owner_a", "").content.decode()
    refused = upload(cast, "owner_a", bank)
    assert refused.status_code == 409 and refused.json()["error"] == "request_closed"
    office = row_of(page(cast, "admin", "office/asked/").content.decode(), bank)
    assert "Δεν χρειάζεται πια</span>" in office and "Άνοιγμα ξανά" in office
    reopened = post(cast, "admin", f"office/requests/{bank}/", {"action": "reopen"})
    assert (
        reopened.status_code == 200 and reopened.json()["message"] == "Το έγγραφο άνοιξε ξανά για τον πελάτη."
    )
    assert line_of(cast, bank).status == "open" and BANK in page(cast, "owner_a", "").content.decode()
    wrong = post(cast, "admin", f"office/requests/{bank}/", {"action": "SYNTHETIC"})
    assert wrong.status_code == 400 and wrong.json()["error"] == "invalid_action"
    assert post(cast, "admin", f"office/requests/{uuid.uuid4()}/", {"action": "close"}).status_code == 404


def test_each_file_sent_shows_its_virus_check_to_both_sides_and_to_the_api(cast, jobs):
    bank, invoices = ask(cast)["lines"]
    several = upload(cast, "owner_a", invoices, "invoices-1.pdf", more=["invoices-2.pdf"])
    assert several.status_code == 201 and several.json()["message"] == (
        "Στάλθηκαν 2 αρχεία στο γραφείο. Ελέγχονται για ιούς πριν τα ανοίξει."
    )
    assert upload(cast, "owner_a", bank, raw=pdf() + MALWARE_MARKER).status_code == 201
    waiting = page(cast, "admin", "office/asked/").content.decode()
    assert (
        "invoices-1.pdf · Ελέγχεται για ιούς" in waiting
        and "/reader/" not in waiting.split('id="requests"')[1]
    )
    jobs.run("scan_document")
    office = page(cast, "admin", "office/asked/").content.decode()
    with tenant_context(cast.A.id):
        clean = str(Document.objects.get(name="invoices-1.pdf").id)
        rejected = str(Document.objects.get(name="bank.pdf").id)
    # A clean file opens; one the scan refused says so, on the office's page and the client's, and never opens.
    assert f"/documents/{clean}/reader/" in office and f"/documents/{rejected}/reader/" not in office
    assert "bank.pdf · Μπλοκαρίστηκε (ιός)" in office
    assert "Στάλθηκε: bank.pdf · Μπλοκαρίστηκε (ιός)" in page(cast, "owner_a", "").content.decode()
    shown = api(key(cast, ["clients:read"])[1]).get(f"/api/office/clients/{AFM['A']}/").json()
    files = {line["id"]: line["files"] for line in shown["requests"]}
    assert files[bank] == [{"id": rejected, "state": "rejected"}]
    assert {"id": clean, "state": "clean"} in files[invoices] and len(files[invoices]) == 2


def test_a_file_whose_virus_check_stopped_for_good_says_so_and_how_to_go_on(cast):
    """A file the scan died on three times stays closed for good, so «Ελέγχεται για ιούς» would
    promise a check that never comes. The client is asked to send it again, the office to ask for a new copy."""
    from apps.documents.services import SCAN_STOPPED

    bank, _invoices = ask(cast)["lines"]
    assert upload(cast, "owner_a", bank).status_code == 201
    with tenant_context(cast.A.id):
        stopped = Document.objects.get(name="bank.pdf")
        Document.objects.filter(id=stopped.id).update(scan_detail=SCAN_STOPPED)
    assert (
        "bank.pdf · Ο έλεγχος ιών σταμάτησε· ζητήστε νέο αντίγραφο"
        in page(cast, "admin", "office/asked/").content.decode()
    )
    today = page(cast, "owner_a", "").content.decode()
    assert "Στάλθηκε: bank.pdf · Ο έλεγχος ιών σταμάτησε· στείλτε το ξανά" in today
    sent = page(cast, "owner_a", "documents/?from=you").content.decode()
    assert "Ο έλεγχος ιών σταμάτησε· στείλτε το ξανά" in sent and "Ελέγχεται για ιούς" not in sent
    shown = api(key(cast, ["clients:read"])[1]).get(f"/api/office/clients/{AFM['A']}/").json()
    assert {line["id"]: line["files"] for line in shown["requests"]}[bank] == [
        {"id": str(stopped.id), "state": "scan_stopped"}
    ]
    listed = api(key(cast, ["content:read"])[1]).get(f"/api/office/clients/{AFM['A']}/files/").json()["files"]
    assert [f["state"] for f in listed if f["id"] == str(stopped.id)] == ["scan_stopped"]


def test_a_file_whose_virus_check_stopped_is_taken_again_when_sent_again(cast):
    """«στείλτε το ξανά» with the same file made no new copy and no new check, and said it was sent."""
    from apps.documents.services import SCAN_STOPPED

    bank, _invoices = ask(cast)["lines"]
    assert upload(cast, "owner_a", bank).status_code == 201
    with tenant_context(cast.A.id):
        Document.objects.filter(name="bank.pdf").update(scan_detail=SCAN_STOPPED)
    assert upload(cast, "owner_a", bank).status_code == 201
    line = line_of(cast, bank)
    with tenant_context(cast.A.id):
        fresh = Document.objects.filter(id__in=line.document_ids).exclude(scan_detail=SCAN_STOPPED)
        assert len(line.document_ids) == 2 and fresh.count() == 1 and fresh.get().scan_state == "quarantined"


def test_the_same_files_again_are_no_new_answer(cast):
    """A retry from an old page, after the office reopened the line, stood it answered again with nothing new,
    cleared the time and the person of the answer, and told nobody."""
    bank, _invoices = ask(cast)["lines"]
    assert upload(cast, "owner_a", bank).status_code == 201
    first = line_of(cast, bank)
    assert (
        upload(cast, "owner_a", bank).status_code == 200
    )  # a retry after a lost answer: the answer already given
    again = line_of(cast, bank)
    assert (again.status, again.answered_at, again.document_ids) == (
        "sent",
        first.answered_at,
        first.document_ids,
    )
    assert post(cast, "admin", f"office/requests/{bank}/", {"action": "reopen"}).status_code == 200
    refused = upload(cast, "owner_a", bank)
    assert refused.status_code == 409 and refused.json()["error"] == "files_already_sent"
    assert line_of(cast, bank).status == "open"


def test_a_file_whose_earlier_copy_left_the_server_is_sent_again(cast):
    bank, _invoices = ask(cast)["lines"]
    assert upload(cast, "owner_a", bank).status_code == 201
    with tenant_context(cast.A.id):
        lock_audit_chain()
        Document.objects.update(
            purged_at=timezone.now()
        )  # the relay's 30 days, as relay.services purges a file
    assert post(cast, "admin", f"office/requests/{bank}/", {"action": "reopen"}).status_code == 200
    assert (
        upload(cast, "owner_a", bank).status_code == 201
    )  # the same file again: the copy on the server is gone
    line = line_of(cast, bank)
    with tenant_context(cast.A.id):
        kept = list(
            Document.objects.filter(id__in=[*line.document_ids, *line.earlier_ids], purged_at__isnull=True)
        )
    # The copy that left is the line's history since it was opened again; the new one answers it.
    assert line.status == "sent" and (len(line.document_ids), len(line.earlier_ids), len(kept)) == (1, 1, 1)
    assert "bank.pdf" in page(cast, "admin", "office/asked/").content.decode()


# REQUESTS-03: with a due date, reminders on the office's days, never after it; the office told once ----------------


def test_reminders_go_on_the_days_chosen_and_nothing_reaches_the_client_after_the_date(cast, monkeypatch):
    at(monkeypatch, athens("2026-11-10", 10))
    item, (line,) = asked(cast, "2026-11-13", reminders="2, 1")
    quiet, _ = asked(cast, "2026-11-13", lines=(INVOICES,), reminders="2, 1")
    with tenant_context(cast.A.id):
        lock_audit_chain()
        document_requests.say_missing(cast.owner_a, RequestLine.objects.get(request=quiet).id, revision=0)
    moment, sent = athens("2026-11-10", 10), []
    while moment < athens("2026-11-20"):  # swept every three hours, as the scheduler would
        at(monkeypatch, moment)
        if sweep(cast):
            sent.append(moment)
        moment += timedelta(hours=3)
    assert sent == [athens("2026-11-11", 10), athens("2026-11-12", 10)]
    with tenant_context(cast.A.id):
        owner = set(
            Notification.objects.filter(
                recipient=cast.owner_a, channel="inapp", event_key__startswith="request"
            ).values_list("event_key", flat=True)
        )
        said = Notification.objects.get(
            event_key=f"request:{item.id}:d1", recipient=cast.owner_a, channel="inapp"
        )
        assert not Notification.objects.filter(recipient=cast.people["helper"]).exists()
    assert owner == {
        f"request-created:{item.id}",
        f"request:{item.id}:d2",
        f"request:{item.id}:d1",
        f"request-created:{quiet.id}",
    }  # answered before its days: no reminder, no lapse
    assert (
        said.action_text == "Αύριο λήγει η προθεσμία για έγγραφα που ζήτησε το γραφείο. Δείτε ποια λείπουν."
    )
    lapsed = notices(cast, "request:")
    lapsed = [n for n in lapsed if n.event_key.endswith(":lapsed")]
    # Once, to each member of the office who handles the client with the tasks right, however often the sweep looks.
    assert sorted(n.recipient_id for n in lapsed) == sorted([cast.admin.pk, cast.people["clerk"].pk])
    assert {n.event_key for n in lapsed} == {f"request:{item.id}:lapsed"} and {
        n.action_text for n in lapsed
    } == {LAPSED_NOTICE}
    with tenant_context(cast.A.id):
        assert RequestLine.objects.get(id=line.id).status == "open"
        waiting = list(Notification.objects.filter(event_key__startswith="request", recipient=cast.owner_a))
        assert waiting and all(should_cancel(n) for n in waiting)  # nothing to the client after the date
        assert not any(should_cancel(n) for n in lapsed)
        lock_audit_chain()
        document_requests.say_missing(cast.owner_a, line.id, revision=0)
        assert all(
            should_cancel(n) for n in lapsed
        )  # answered while it waited: the office's notice is not sent


def test_a_held_reminder_is_not_sent_with_its_old_words_and_one_without_the_right_is_not_sent(
    cast, monkeypatch
):
    at(monkeypatch, athens("2026-11-10", 10))
    item, _ = asked(cast, "2026-11-13", reminders="2")
    at(monkeypatch, athens("2026-11-11", 10))
    assert sweep(cast) == 1
    with tenant_context(cast.A.id):
        held = list(Notification.objects.filter(event_key=f"request:{item.id}:d2"))
        notice = list(Notification.objects.filter(event_key=f"request-created:{item.id}"))
        assert held and not any(should_cancel(n) for n in held + notice)
        at(monkeypatch, athens("2026-11-12", 8))
        assert all(should_cancel(n) for n in held) and not any(should_cancel(n) for n in notice)
    set_rights(cast, "rep", ["documents", "messages"])
    with tenant_context(cast.A.id):
        assert all(should_cancel(n) for n in notice if n.recipient_id == cast.people["rep"].pk)


def test_without_a_date_there_are_no_reminders_and_a_reminder_skips_the_first_twelve_hours(cast, monkeypatch):
    at(monkeypatch, athens("2026-11-10", 22))
    item, _ = asked(cast, reminders="3")
    assert item.due_at is None and item.reminder_days == [] and item.next_reminder_at is None
    late, _ = asked(
        cast, "2026-11-12"
    )  # the office's own days, 14, 7 and 2: the 2-day one is within 12 hours
    assert late.reminder_days == [14, 7, 2] and late.next_reminder_at is None
    at(monkeypatch, athens("2026-11-20", 10))
    assert sweep(cast) == 0
    assert {n.event_key for n in notices(cast, "request")} == {
        f"request-created:{item.id}",
        f"request-created:{late.id}",
        f"request:{late.id}:lapsed",
    }


def test_the_clients_words_with_does_not_exist_leave_after_thirty_days(cast, monkeypatch):
    at(monkeypatch, athens("2026-11-10", 10))
    _item, (line,) = asked(cast)
    with tenant_context(cast.A.id):
        lock_audit_chain()
        document_requests.say_missing(cast.owner_a, line.id, "SYNTHETIC ήταν κλειστός", revision=0)
    at(monkeypatch, athens("2026-12-11", 10))
    sweep(cast)
    kept = line_of(cast, line.id)
    assert kept.status == "missing" and bytes(kept.answer_enc) == b""


def test_a_read_only_client_still_has_its_lapse_told_and_its_words_removed(cast, monkeypatch):
    """The pause stops what reaches the client, not what reaches the office or what the 30 days remove."""
    at(monkeypatch, athens("2026-11-10", 10))
    item, _ = asked(cast, "2026-11-13")
    _answered, (line,) = asked(cast, lines=(INVOICES,))
    with tenant_context(cast.A.id):
        lock_audit_chain()
        document_requests.say_missing(cast.owner_a, line.id, "SYNTHETIC ήταν κλειστός", revision=0)
    flags(cast, read_only=True)
    at(monkeypatch, athens("2026-12-11", 10))
    errors = io.StringIO()
    call_command("sweep", business=[str(cast.A.id)], stdout=io.StringIO(), stderr=errors)
    assert not errors.getvalue(), errors.getvalue()
    lapsed = notices(cast, f"request:{item.id}:lapsed")
    assert sorted(n.recipient_id for n in lapsed) == sorted([cast.admin.pk, cast.people["clerk"].pk])
    assert bytes(line_of(cast, line.id).answer_enc) == b""
    assert not [n for n in notices(cast, f"request:{item.id}:d") if n.recipient_id == cast.owner_a.pk]


# REQUESTS-04: the office's numbers --------------------------------------------------------------------------------


def test_the_office_start_page_counts_documents_open_late_and_answered(cast, jobs):
    made = ask(cast, due_date=(timezone.localdate() + timedelta(days=5)).isoformat())
    assert upload(cast, "owner_a", made["lines"][0]).status_code == 201
    office = cast.client("admin").get("/office/").content.decode()
    assert "απαντημένο έγγραφο" not in office and "1 έγγραφο σε αναμονή" in office  # still being checked
    jobs.run("scan_document")
    office = cast.client("admin").get("/office/").content.decode()
    assert "1 απαντημένο έγγραφο" in office and "1 έγγραφο σε αναμονή" in office
    with tenant_context(cast.A.id):
        lock_audit_chain()
        DocumentRequest.objects.update(due_at=timezone.now() - timedelta(hours=1))
        refresh()  # as the sweep counts again what time changed
    office = cast.client("admin").get("/office/").content.decode()
    # A line past its date is counted once, as late, not also as waiting (as deadlines count late apart from soon).
    assert "1 εκπρόθεσμο έγγραφο" in office and "σε αναμονή" not in office
    secret = key(cast, ["clients:read"])[1]
    shown = api(secret).get(f"/api/office/clients/{AFM['A']}/").json()
    assert shown["request_counts"] == {"open": 0, "late": 1, "answered": 1} and shown["attention"] is True
    # The list of clients says why one needs the office: an agent watching hundreds needs no call per client.
    listed = {row["afm"]: row for row in api(secret).get("/api/office/clients/").json()["clients"]}
    assert (
        listed[AFM["A"]]["requests"] == {"open": 0, "late": 1, "answered": 1}
        and listed[AFM["A"]]["attention"]
    )
    assert listed[AFM["B"]]["requests"] == {"open": 0, "late": 0, "answered": 0}


# REQUESTS-05: the office's API and its agent ---------------------------------------------------------------------


def test_the_api_asks_many_clients_once_by_key_and_closes_a_line(cast):
    secret = key(cast, ["clients:read", "requests:write"])[1]
    items = [
        {
            "afm": AFM[c],
            "key": BANK_REQUEST,
            "lines": [BANK, {"title": INVOICES, "period": "2026-Q3", "note": "SYNTHETIC όλα"}],
            "due_date": (timezone.localdate() + timedelta(days=10)).isoformat(),
            "reminders": [3],
        }
        for c in "AB"
    ]
    first = batch(secret, "requests", items)
    assert first.status_code == 200 and first.json()["done"] == 2, first.content
    again = batch(secret, "requests", items).json()["results"]
    assert [r["created"] for r in first.json()["results"]] == [True, True] and [
        r["created"] for r in again
    ] == [False, False]
    assert [r["id"] for r in again] == [r["id"] for r in first.json()["results"]]
    assert len(notices(cast, "request-created:")) == 2  # owner and representative, once
    bank, invoices = first.json()["results"][0]["lines"]
    assert (
        post(
            cast, "owner_a", f"requests/{invoices}/missing/", {"note": "SYNTHETIC private words"}
        ).status_code
        == 200
    )
    shown = api(secret).get(f"/api/office/clients/{AFM['A']}/").json()
    lines = {line["id"]: line for line in shown["requests"]}
    assert (
        lines[bank]["title"] == BANK
        and lines[bank]["status"] == "open"
        and lines[bank]["key"] == BANK_REQUEST
    )
    assert lines[invoices]["period"] == "2026-Q3" and lines[invoices]["note"] == "SYNTHETIC όλα"
    assert lines[invoices]["status"] == "missing" and "SYNTHETIC private words" not in json.dumps(shown)
    # Read before the client answered, the line's revision closes nothing: the answer is not in what was read.
    early = batch(secret, "requests/close", [{"afm": AFM["A"], "line": invoices, "revision": 0}])
    assert early.status_code == 207 and early.json()["results"][0]["error"] == "request_changed"
    assert line_of(cast, invoices).status == "missing"
    closed = batch(
        secret,
        "requests/close",
        [
            {"afm": AFM["A"], "line": invoices, "revision": lines[invoices]["revision"]},
            {"afm": AFM["A"], "line": str(uuid.uuid4()), "revision": 0},
        ],
    )
    assert closed.status_code == 207
    assert closed.json()["results"][0] == {
        "afm": AFM["A"],
        "ok": True,
        "line": invoices,
        "status": "closed",
        "closed_as": "missing",
    }
    assert closed.json()["results"][1]["error"] == "line_not_found"
    assert invoices not in {
        line["id"] for line in api(secret).get(f"/api/office/clients/{AFM['A']}/").json()["requests"]
    }
    keyless = batch(secret, "requests", [{"afm": AFM["A"], "lines": [BANK]}])
    assert keyless.status_code == 207 and keyless.json()["results"][0]["error"] == "key_required"
    many = batch(
        secret, "requests", [{"afm": AFM["A"], "key": f"SYNTHETIC-{n}", "lines": [BANK]} for n in range(26)]
    )
    assert many.status_code == 413 and many.json()["error"] == "too_many_items"
    reader = key(cast, ["clients:read"])[1]
    assert batch(reader, "requests", items).status_code == 403
    assert (
        batch(reader, "requests/close", [{"afm": AFM["A"], "line": bank, "revision": 0}]).status_code == 403
    )


def test_another_request_under_a_used_key_is_refused_and_the_same_one_again_is_answered(cast):
    """Other documents, another date or other reminder days under a used key
    were answered with the first request (200, created: false), so the client never saw them; in the connector two
    requests of one client under one key both read as done. A deadline in the same case was already refused."""
    secret = key(cast)[1]
    first = {
        "afm": AFM["A"],
        "key": BANK_REQUEST,
        "lines": [{"title": BANK, "period": "2026-09", "note": "SYNTHETIC όλοι οι λογαριασμοί"}],
        "due_date": (timezone.localdate() + timedelta(days=10)).isoformat(),
        "reminders": [3],
    }
    made = batch(secret, "requests", [first]).json()["results"][0]
    assert made["created"] is True
    again = batch(secret, "requests", [first]).json()["results"][0]  # a retry after a lost answer
    assert again["created"] is False and again["id"] == made["id"] and again["lines"] == made["lines"]
    for other in (
        {"lines": [BANK, INVOICES]},
        {"lines": [{"title": BANK, "period": "2026-10", "note": "SYNTHETIC όλοι οι λογαριασμοί"}]},
        {"lines": [{"title": BANK, "period": "2026-09", "note": "SYNTHETIC άλλη σημείωση"}]},
        {"due_date": (timezone.localdate() + timedelta(days=11)).isoformat()},
        {"reminders": [5]},
    ):
        row = batch(secret, "requests", [{**first, **other}]).json()["results"][0]
        assert row["error"] == "key_reused" and "κλειδί" in row["message"], row
    with tenant_context(cast.A.id):
        assert DocumentRequest.objects.count() == 1 and RequestLine.objects.count() == 1
    assert len(notices(cast, "request-created:")) == 2  # owner and representative, told once
    text, failed = call(
        connector(secret),
        "ask_for_documents",
        {
            "items": [
                {"afm": AFM["A"], "key": "SYNTHETIC-two", "lines": [BANK]},
                {"afm": AFM["A"], "key": "SYNTHETIC-two", "lines": [INVOICES]},
            ]
        },
    )
    assert failed and "Items 1 and 2" in text and "Nothing was sent" in text
    with tenant_context(cast.A.id):
        assert DocumentRequest.objects.count() == 1


def test_a_request_sent_again_without_the_reminder_days_it_first_gave_is_refused(cast):
    """A request made with «no reminders» (or with its own days) and sent again under the same key
    without the field was answered as the same request, so the office was not told that its second instruction
    differed. A deadline in the same case was already refused. An honest retry, and a request made before the
    creation record said whether the days were given, are answered as before."""
    from apps.audit.models import AuditEvent

    secret = key(cast)[1]
    due = (timezone.localdate() + timedelta(days=10)).isoformat()

    def send(name, **fields):
        item = {"afm": AFM["A"], "key": name, "lines": [BANK], "due_date": due, **fields}
        return batch(secret, "requests", [item]).json()["results"][0]

    def days(name):
        with tenant_context(cast.A.id):
            return list(DocumentRequest.objects.get(external_key=name).reminder_days)

    # Given the first time, left out the second: refused, and what was stored stays.
    for name, given in (("SYNTHETIC-none", []), ("SYNTHETIC-three", [3])):
        assert send(name, reminders=given)["created"] is True
        assert send(name)["error"] == "key_reused", name
        assert (
            send(name, reminders=given)["created"] is False
        )  # the same instruction again is the same request
        assert days(name) == given
    # Left out both times: the office's own days, and the retry is answered with the first.
    made = send("SYNTHETIC-default")
    again = send("SYNTHETIC-default")
    assert made["created"] is True and again["created"] is False and again["id"] == made["id"]
    assert (
        send("SYNTHETIC-default", reminders=days("SYNTHETIC-default"))["created"] is False
    )  # the same days, said
    assert send("SYNTHETIC-default", reminders=[5])["error"] == "key_reused"
    # Without a day there are no reminders either way.
    plain = {"afm": AFM["A"], "key": "SYNTHETIC-no-day", "lines": [BANK]}
    assert batch(secret, "requests", [{**plain, "reminders": [3]}]).json()["results"][0]["created"] is True
    assert batch(secret, "requests", [plain]).json()["results"][0]["created"] is False
    # The creation record says which it was.
    with tenant_context(cast.A.id):
        said = {
            name: AuditEvent.objects.get(
                event="request.created", object_id=str(DocumentRequest.objects.get(external_key=name).id)
            ).metadata["explicit_reminders"]
            for name in ("SYNTHETIC-none", "SYNTHETIC-three", "SYNTHETIC-default", "SYNTHETIC-no-day")
        }
    assert said == {
        "SYNTHETIC-none": True,
        "SYNTHETIC-three": True,
        "SYNTHETIC-default": False,
        "SYNTHETIC-no-day": False,
    }
    # A request made before the record said so (its own days stored, nothing said): the field left out is still the
    # same request, and other days are still refused.
    from apps.audit.services import record
    from apps.obligations.services import due_from

    with tenant_context(cast.A.id):
        lock_audit_chain()
        legacy = DocumentRequest(
            due_at=due_from({"due_date": due}), external_key="SYNTHETIC-legacy", reminder_days=[3]
        )
        legacy.business_id = cast.A.id
        legacy.save()
        line = RequestLine(request=legacy, position=0, title=BANK, period="")
        line.business_id = cast.A.id
        line.save()
        record("request.created", legacy.id, None, {"lines": 1, "key": "SYNTHETIC-legacy"}, "service")
    replay = send("SYNTHETIC-legacy")
    assert replay["created"] is False and replay["id"] == str(legacy.id)
    assert send("SYNTHETIC-legacy", reminders=[5])["error"] == "key_reused"
    assert days("SYNTHETIC-legacy") == [3]
    with tenant_context(cast.A.id):
        assert DocumentRequest.objects.count() == 5


def test_the_agent_asks_for_documents_and_reads_each_line(cast):
    agent = connector(key(cast)[1])
    sent, failed = call(
        agent,
        "ask_for_documents",
        {"items": [{"afm": AFM["A"], "key": BANK_REQUEST, "lines": [{"title": BANK}]}]},
    )
    assert not failed and sent["done"] == 1 and sent["results"][0]["created"] is True
    status, failed = call(agent, "client_status", {"afm": AFM["A"]})
    assert not failed and [line["title"] for line in status["requests"]] == [BANK]
    assert status["request_counts"] == {"open": 1, "late": 0, "answered": 0}
    # What the office has dealt with the agent closes too; a person can open it again from the client's page. A
    # line nobody answered is not closed as received: the agent says the office needs it no longer.
    line = {
        "afm": AFM["A"],
        "line": status["requests"][0]["id"],
        "revision": status["requests"][0]["revision"],
    }
    unanswered, failed = call(agent, "close_document_requests", {"items": [line]})
    assert failed and "nothing_received" in unanswered
    closed, failed = call(
        agent,
        "close_document_requests",
        {
            "items": [
                {**line, "action": "drop"},
                {"afm": AFM["A"], "line": str(uuid.uuid4()), "revision": 0},
            ]
        },
    )
    assert not failed and closed["done"] == 1 and closed["of"] == 2
    assert (closed["results"][0]["status"], closed["results"][0]["closed_as"]) == ("closed", "dropped")
    assert closed["results"][1]["error"] == "line_not_found"
    status, _ = call(agent, "client_status", {"afm": AFM["A"]})
    assert status["requests"] == [] and BANK not in page(cast, "owner_a", "").content.decode()
    with tenant_context(cast.A.id):
        assert RequestLine.objects.get(title=BANK).closed_by_id is not None
    listed, _ = call(agent, "list_clients", {"needs_attention": False})
    assert listed["clients"][0]["requests"] == {"open": 0, "late": 0, "answered": 0}


def test_the_agent_reads_the_lines_past_the_first_hundred(cast):
    """Client_status gave the first 100 lines not closed, and nothing gave the rest."""
    made = [
        line
        for batch in range(4)
        for line in asked(cast, lines=[f"SYNTHETIC {batch}-{n}" for n in range(30)])[1]
    ]
    agent = connector(key(cast)[1])
    status, failed = call(agent, "client_status", {"afm": AFM["A"]})
    assert (
        not failed
        and len(status["requests"]) == 100
        and status["requests_next"] == status["requests"][-1]["id"]
    )
    with tenant_context(
        cast.A.id
    ):  # the line a page ended on was closed meanwhile: the next page still follows it
        RequestLine.objects.filter(id=status["requests_next"]).update(
            status="closed", closed_at=timezone.now()
        )
    rest, failed = call(agent, "document_requests", {"afm": AFM["A"], "after": status["requests_next"]})
    assert not failed and rest["next"] is None
    assert [line["id"] for line in status["requests"] + rest["requests"]] == [str(line.id) for line in made]
    _, failed = call(agent, "document_requests", {"afm": AFM["A"], "after": str(uuid.uuid4())})
    assert failed


# REQUESTS-07: whoever asked is told of the client's answers -------------


def answers(cast, who="admin"):
    """The notices of the client's answers that `who` was given, every channel."""
    with tenant_context(cast.A.id):
        return list(
            Notification.objects.filter(
                event_key__startswith="request-answered:", recipient=cast.people[who]
            ).order_by("created_at")
        )


def test_whoever_asked_is_told_of_an_answer_once_and_not_again_while_it_is_unread(cast):
    bank, invoices = ask(cast)["lines"]  # the administrator asks, from the client's page
    assert upload(cast, "owner_a", bank, "bank-1.pdf", more=["bank-2.pdf"]).status_code == 201
    told = answers(cast)
    # Two files in one send are one answer: one notice, by the office's channels, to the client's page for the office.
    assert sorted(n.channel for n in told) == ["email", "inapp"] and len({n.event_key for n in told}) == 1
    assert {n.action_text for n in told} == {
        f"Ο πελάτης SYNTHETIC Alpha απάντησε στο αίτημα εγγράφων: {BANK}."
    }
    assert {n.path for n in told} == {cast.page(cast.A, "office/asked/")}
    assert answers(cast, "clerk") == [] and answers(cast, "owner_a") == []  # only whoever asked
    # A burst: another answer while the first notice is unread adds none; the client's page shows both.
    assert (
        post(cast, "rep", f"requests/{invoices}/missing/", {"note": "SYNTHETIC private words"}).status_code
        == 200
    )
    assert len(answers(cast)) == 2
    assert page(cast, "admin", "office/asked/").status_code == 200  # the page the notice leads to reads it
    assert post(cast, "admin", f"office/requests/{invoices}/", {"action": "reopen"}).status_code == 200
    assert (
        post(cast, "rep", f"requests/{invoices}/missing/", {"note": "SYNTHETIC private words"}).status_code
        == 200
    )
    later = [n for n in answers(cast) if n.event_key not in {t.event_key for t in told}]
    assert {n.action_text for n in later} == {
        f"Ο πελάτης SYNTHETIC Alpha απάντησε στο αίτημα εγγράφων: {INVOICES}."
    }
    assert not any("private words" in n.action_text for n in answers(cast))  # never the client's words
    assert page(cast, "admin", "office/asked/").status_code == 200
    assert (
        upload(cast, "owner_a", bank, "bank-1.pdf").status_code == 200
    )  # the same file again: no new answer
    assert len(answers(cast)) == 4
    from apps.notifications.display import notice_kind

    assert notice_kind(later[0].event_key) == "file"  # on «Αποστολές» as a document, not as a security change


def test_nobody_is_told_who_lost_the_tasks_right_or_the_client_or_when_the_assistant_asked(cast, jobs):
    clerk_asked = ask(cast, who="clerk")["lines"]
    admin_asked = ask(cast)["lines"]
    set_rights(cast, "clerk", ["messages", "documents"])
    assert upload(cast, "owner_a", clerk_asked[0]).status_code == 201
    assert answers(cast, "clerk") == []  # no longer the tasks right
    assert post(cast, "rep", f"requests/{admin_asked[0]}/missing/", {}).status_code == 200
    assert len(answers(cast, "admin")) == 2  # a colleague who still holds it is told of their own request
    set_rights(cast, "clerk", ["messages", "documents", "tasks"])
    clerk = FirmStaff.objects.get(person=cast.clerk)
    assert (
        cast.client("admin")
        .post(
            "/office/assignments/",
            {"staff_id": str(clerk.id), "business_id": str(cast.A.id), "revoke": True},
            content_type="application/json",
            headers=JSON,
        )
        .status_code
        == 200
    )
    assert post(cast, "rep", f"requests/{clerk_asked[1]}/missing/", {}).status_code == 200
    assert answers(cast, "clerk") == []  # no longer handles the client
    # Asked through the office's API: the assistant asked, and nobody else is told; the counts show the answer.
    secret = key(cast, ["clients:read", "requests:write"])[1]
    made = batch(secret, "requests", [{"afm": AFM["A"], "key": BANK_REQUEST, "lines": [BANK]}]).json()[
        "results"
    ][0]
    with tenant_context(cast.A.id):
        before = Notification.objects.filter(event_key__startswith="request-answered:").count()
    assert post(cast, "owner_a", f"requests/{made['lines'][0]}/missing/", {}).status_code == 200
    with tenant_context(cast.A.id):
        assert Notification.objects.filter(event_key__startswith="request-answered:").count() == before
    jobs.run("scan_document")  # an answer with files counts once one of them is clean
    shown = api(secret).get(f"/api/office/clients/{AFM['A']}/").json()
    assert shown["request_counts"]["answered"] == 4 and shown["attention"] is True


def test_a_waiting_notice_of_an_answer_is_not_sent_once_the_line_is_closed_or_the_right_is_gone(cast, jobs):
    bank, invoices = ask(cast)["lines"]
    assert upload(cast, "owner_a", bank).status_code == 201
    jobs.run("scan_document")  # «Κλείσιμο» is of a file the office can open
    assert post(cast, "rep", f"requests/{invoices}/missing/", {}).status_code == 200
    with tenant_context(cast.A.id):
        [waiting] = [n for n in answers(cast) if n.channel == "email"]
        assert not should_cancel(waiting)
    assert post(cast, "clerk", f"office/requests/{bank}/", {"action": "close"}).status_code == 200
    with tenant_context(cast.A.id):
        assert should_cancel(waiting)  # a colleague closed it meanwhile: nothing left to tell
        settled = Notification.objects.filter(event_key__startswith=f"request-answered:{bank}:")
        assert {n.status for n in settled} == {"cancelled"}  # every channel, at the close itself
    assert post(cast, "admin", f"office/requests/{bank}/", {"action": "reopen"}).status_code == 200
    assert upload(cast, "owner_a", bank, "bank-2.pdf", pdf(("SYNTHETIC bank 2",))).status_code == 201
    with tenant_context(cast.A.id):
        # The settled answer's notice stays cancelled, and no longer silences the new answer's.
        waiting.refresh_from_db()
        assert waiting.status == "cancelled"
        [fresh] = [n for n in answers(cast) if n.channel == "email" and n.status != "cancelled"]
        assert not should_cancel(fresh)
    set_rights(cast, "admin", ["messages", "documents"])
    with tenant_context(cast.A.id):
        assert should_cancel(fresh)


# REQUESTS-06: tenant data, under forced row-level security --------------------------------------------------------


def test_requests_are_tenant_rows_under_forced_row_level_security(cast):
    _item, (line,) = asked(cast)
    tables = ("obligations_documentrequest", "obligations_requestline")
    listed = json.loads(
        (Path(__file__).resolve().parents[2] / "docs" / "SCOPED_TABLES.json").read_text("utf-8")
    )
    assert set(tables) <= set(listed)
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT relname, relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = ANY(%s)",
            [list(tables)],
        )
        assert sorted(cursor.fetchall()) == [(table, True, True) for table in tables]
        for table in tables:  # without a tenant, nothing
            cursor.execute(f"SELECT count(*) FROM {table}")
            assert cursor.fetchone()[0] == 0
    with tenant_context(cast.B.id):
        assert not RequestLine.objects.filter(id=line.id).exists()
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute("UPDATE obligations_requestline SET title = 'x' WHERE id = %s", [line.id])
            assert cursor.rowcount == 0
        with pytest.raises(ProgrammingError, match="row-level security"):
            with transaction.atomic(), connection.cursor() as cursor:
                cursor.execute(
                    "INSERT INTO obligations_documentrequest (id, business_id, created_at, updated_at, "
                    "reminder_days, external_key) VALUES (%s, %s, now(), now(), '[]', '')",
                    [uuid.uuid4(), cast.A.id],
                )
    # A line of one client is never reached from another's page, even by its id.
    assert post(cast, "owner_b", f"requests/{line.id}/missing/", {}, business=cast.B).status_code == 404
    assert (
        post(cast, "admin", f"office/requests/{line.id}/", {"action": "close"}, business=cast.B).status_code
        == 404
    )
    assert line_of(cast, line.id).status == "open"


def test_closing_the_line_behind_a_waiting_notice_tells_of_the_answer_it_stood_for_and_stops_one_being_sent(
    cast, jobs
):
    """The second answer made no notice while the first one's waited; closing the first left the maker
    told of neither. A notice being sent when its line closed was tried again after a refusal."""
    bank, invoices = ask(cast)["lines"]
    assert upload(cast, "owner_a", bank).status_code == 201
    jobs.run("scan_document")  # «Κλείσιμο» is of a file the office can open
    assert post(cast, "rep", f"requests/{invoices}/missing/", {}).status_code == 200
    with tenant_context(cast.A.id):
        assert not Notification.objects.filter(event_key__startswith=f"request-answered:{invoices}:").exists()
        Notification.objects.filter(
            event_key__startswith=f"request-answered:{bank}:", channel="email"
        ).update(
            lease_hash="SYNTHETIC-lease", lease_until=timezone.now() + timedelta(minutes=2)
        )  # being sent
    assert post(cast, "clerk", f"office/requests/{bank}/", {"action": "close"}).status_code == 200
    with tenant_context(cast.A.id):
        settled = Notification.objects.filter(event_key__startswith=f"request-answered:{bank}:")
        assert {n.status for n in settled} == {"cancelled"}
        told = Notification.objects.filter(event_key__startswith=f"request-answered:{invoices}:")
        assert {n.channel for n in told} == {"inapp", "email"} and not any(should_cancel(n) for n in told)
        assert {n.recipient_id for n in told} == {cast.admin.pk}


def test_a_second_close_behind_a_replacement_notice_still_tells_of_an_earlier_answer(cast, jobs):
    """Three answers, one notice; closing the first made one for the third, and closing the third
    then looked only after that replacement's own time and left the second untold."""
    first, second, third = ask(cast, lines="SYNTHETIC ένα\nSYNTHETIC δύο\nSYNTHETIC τρία")["lines"]
    assert upload(cast, "owner_a", first).status_code == 201
    jobs.run("scan_document")  # «Κλείσιμο» is of a file the office can open
    for line in (second, third):
        assert post(cast, "rep", f"requests/{line}/missing/", {}).status_code == 200
    for line in (first, third):  # a colleague of the maker closes them before any notice is opened
        assert post(cast, "clerk", f"office/requests/{line}/", {"action": "close"}).status_code == 200
    with tenant_context(cast.A.id):
        told = Notification.objects.filter(
            event_key__startswith=f"request-answered:{second}:", channel="inapp"
        )
        assert [n.status for n in told] == ["queued"] and not should_cancel(told[0])


def test_an_answer_or_a_close_from_before_the_line_was_opened_again_is_refused(cast):
    """«Δεν υπάρχει» sent again after its answer was lost, the office having closed the line and opened it
    again meanwhile, answered the line anew. So did an automation's close sent again."""
    bank, invoices = ask(cast)["lines"]
    assert 'name="revision" value="0"' in page(cast, "owner_a", "").content.decode()
    assert post(cast, "owner_a", f"requests/{bank}/missing/", {"revision": 0}).status_code == 200
    for action in ("close", "reopen"):
        assert post(cast, "admin", f"office/requests/{bank}/", {"action": action}).status_code == 200
    stale = post(cast, "owner_a", f"requests/{bank}/missing/", {"revision": 0})
    assert (stale.status_code, stale.json()["error"]) == (409, "request_changed")
    with tenant_context(cast.A.id):
        line = RequestLine.objects.get(id=bank)
        assert (line.status, line.revision) == ("open", 3)  # the answer, the close and the opening again
    assert post(cast, "owner_a", f"requests/{bank}/missing/", {"revision": 3}).status_code == 200
    secret = key(cast, ["clients:read", "requests:write"])[1]
    revision = {
        row["id"]: row["revision"]
        for row in api(secret).get(f"/api/office/clients/{AFM['A']}/").json()["requests"]
    }[invoices]
    drop = {"afm": AFM["A"], "line": invoices, "revision": revision, "action": "drop"}  # nobody answered it
    assert batch(secret, "requests/close", [drop]).status_code == 200
    assert post(cast, "admin", f"office/requests/{invoices}/", {"action": "reopen"}).status_code == 200
    again = batch(secret, "requests/close", [drop]).json()
    assert again["results"][0]["error"] == "request_changed"
    with tenant_context(cast.A.id):
        assert RequestLine.objects.get(id=invoices).status == "open"


def test_every_answer_and_close_needs_the_lines_revision_and_a_second_persons_note_is_not_dropped(cast):
    """Without a revision an answer or a close was taken as current, and files never
    sent one: a page from before a close and an opening again answered the line anew, an automation's close sent again
    closed it again. A second person's different «Δεν υπάρχει» was reported kept and dropped."""
    bank, invoices = ask(cast)["lines"]
    assert 'name="revision" value="0"><label class="drop"' in page(cast, "owner_a", "").content.decode()
    for refused in (
        post(cast, "owner_a", f"requests/{invoices}/missing/", {"revision": None}),
        upload(cast, "owner_a", bank, revision=None),
        post(cast, "admin", f"office/requests/{bank}/", {"action": "close", "revision": None}),
    ):
        assert (refused.status_code, refused.json()["error"]) == (400, "revision_required")
    secret = key(cast, ["clients:read", "requests:write"])[1]
    keyless = batch(secret, "requests/close", [{"afm": AFM["A"], "line": bank}]).json()["results"][0]
    assert keyless["error"] == "revision_required"
    for action in ("drop", "reopen"):  # nobody answered the line: closed as no longer needed
        assert post(cast, "admin", f"office/requests/{bank}/", {"action": action}).status_code == 200
    stale = upload(cast, "owner_a", bank, revision=0)
    assert (stale.status_code, stale.json()["error"]) == (409, "request_changed")
    with tenant_context(cast.A.id):
        assert RequestLine.objects.get(id=bank).status == "open"
    said = post(cast, "owner_a", f"requests/{invoices}/missing/", {"note": "SYNTHETIC δεν έχει"})
    assert said.status_code == 200
    assert (
        post(cast, "owner_a", f"requests/{invoices}/missing/", {"note": "SYNTHETIC δεν έχει"}).status_code
        == 200
    )
    other = post(cast, "rep", f"requests/{invoices}/missing/", {"note": "SYNTHETIC άλλη εξήγηση"})
    assert (other.status_code, other.json()["error"]) == (409, "request_answered")
    with tenant_context(cast.A.id):
        assert RequestLine.objects.get(id=invoices).answered_by_id == cast.owner_a.pk
    closed = post(cast, "admin", f"office/requests/{invoices}/", {"action": "close"})
    assert closed.status_code == 200
    again = post(cast, "admin", f"office/requests/{invoices}/", {"action": "close", "revision": None})
    assert (
        again.status_code == 200
    )  # closed already: the same close again changes nothing and needs no revision


def test_a_forms_reference_names_only_its_own_request(cast):
    """The form's reference was the request's name as it came, in the automation's names: another
    person's form, the same form changed, or an automation's key "form:<reference>" was answered with another
    request."""
    first = ask(cast, client_reference="SYNTHETIC-form-9")
    assert (
        ask(cast, client_reference="SYNTHETIC-form-9")["id"] == first["id"]
    )  # sent again after a lost answer
    assert ask(cast, who="clerk", client_reference="SYNTHETIC-form-9")["id"] != first["id"]
    assert ask(cast, client_reference="SYNTHETIC-form-9", period="2026-08")["id"] != first["id"]
    secret = key(cast, ["clients:read", "requests:write"])[1]
    refused = batch(
        secret, "requests", [{"afm": AFM["A"], "key": "form:SYNTHETIC-form-9", "lines": [BANK]}]
    ).json()
    assert refused["results"][0]["error"] == "key_reserved"


def test_a_reminder_nobody_may_be_given_is_not_counted_as_made(cast):
    """A request's reminder fell due after every client person had lost the tasks right; nothing was
    made and «Ετοιμάστηκε 1 υπενθύμιση» was said."""
    from apps.businesses.models import Membership
    from core.policy import OFFICE

    item, _lines = asked(cast, due_date=(timezone.localdate() + timedelta(days=10)).isoformat())
    with tenant_context(cast.A.id):
        DocumentRequest.objects.filter(id=item.id).update(
            next_reminder_at=timezone.now() - timedelta(minutes=1)
        )
        for member in Membership.objects.exclude(role__in=OFFICE):
            member.rights = [right for right in member.rights if right != "tasks"]
            member.save(update_fields=["rights"])
    said = post(cast, "admin", "office/reminders/run/").json()
    assert (said["scheduled"], said["message"]) == (0, "Δεν ετοιμάστηκε καμία νέα υπενθύμιση.")


def test_closing_document_request_line_marks_client_files_received(cast):
    """Closing a document request line marks its clean client files as received by the office."""
    from apps.documents.models import Document

    _item, (line,) = asked(cast)
    assert upload(cast, "owner_a", line.id, revision=0).status_code in (200, 201)
    with tenant_context(cast.A.id):
        doc_id = RequestLine.objects.get(id=line.id).document_ids[0]
        Document.objects.filter(id=doc_id).update(scan_state="clean", scanned_at=timezone.now())
        assert not Document.objects.get(id=doc_id).office_accepted
    stale = post(cast, "admin", f"office/requests/{line.id}/", {"action": "close", "revision": 0})
    assert stale.status_code == 409  # a page from before the file was sent takes nothing as received
    with tenant_context(cast.A.id):
        assert not Document.objects.get(id=doc_id).office_accepted
    closed = post(cast, "admin", f"office/requests/{line.id}/", {"action": "close"})
    assert closed.status_code == 200, closed.content
    with tenant_context(cast.A.id):
        doc = Document.objects.get(id=doc_id)
        assert doc.office_accepted and doc.accepted_by_id == cast.admin.pk and doc.accepted_at is not None
    assert (
        "Το παρέλαβε το γραφείο"
        in cast.client("owner_a").get(cast.page(cast.A, "documents/?from=you")).content.decode()
    )


# A page from before the client's latest answer neither closes the line nor takes its files ----------------------


def test_a_close_from_a_page_older_than_the_clients_latest_answer_is_refused_and_takes_nothing(cast, jobs):
    """The office's page showed one file, the client sent a second, and «Κλείσιμο» from
    that page closed the line, marked both files received and stopped the notices of the second."""
    bank, invoices = ask(cast)["lines"]
    assert upload(cast, "owner_a", bank, "first.pdf", raw=pdf(("SYNTHETIC first",))).status_code == 201
    jobs.run("scan_document")
    shown = mark_of(cast, bank)  # what the page the office has open carries
    desk = page(cast, "admin", "office/asked/").content.decode()
    assert "first.pdf" in desk and "second.pdf" not in desk and f'name="revision" value="{shown}"' in desk
    assert upload(cast, "owner_a", bank, "second.pdf", raw=pdf(("SYNTHETIC second",))).status_code == 201
    jobs.run("scan_document")

    def told():
        with tenant_context(cast.A.id):
            return sorted(
                Notification.objects.filter(event_key__startswith=f"request-answered:{bank}:").values_list(
                    "channel", "status"
                )
            )

    before = told()
    stale = post(cast, "admin", f"office/requests/{bank}/", {"action": "close", "revision": shown})
    assert (stale.status_code, stale.json()["error"]) == (409, "request_changed")
    assert "Ανανεώστε τη σελίδα" in stale.json()["message"]
    with tenant_context(cast.A.id):
        line = RequestLine.objects.get(id=bank)
        assert line.status == "sent" and len(line.document_ids) == 2
        assert not Document.objects.filter(id__in=line.document_ids, office_accepted=True).exists()
    assert before and told() == before  # no notice of the answer was stopped
    # The page as it is now shows both files, and closes the line once.
    fresh = page(cast, "admin", "office/asked/").content.decode()
    assert "first.pdf" in fresh and "second.pdf" in fresh
    closed = post(cast, "admin", f"office/requests/{bank}/", {"action": "close"})
    assert closed.status_code == 200 and closed.json()["status"] == "closed"
    with tenant_context(cast.A.id):
        received = Document.objects.filter(
            id__in=line.document_ids, office_accepted=True, accepted_by=cast.admin
        )
        assert received.count() == 2
    again = post(cast, "admin", f"office/requests/{bank}/", {"action": "close", "revision": shown})
    assert again.status_code == 200 and again.json()["status"] == "closed"  # closed already: nothing to judge
    # «Δεν υπάρχει» is an answer too: a page from before it does not close over the client's words.
    before_words = mark_of(cast, invoices)
    assert (
        post(cast, "rep", f"requests/{invoices}/missing/", {"note": "SYNTHETIC δεν εκδόθηκαν"}).status_code
        == 200
    )
    unseen = post(
        cast, "admin", f"office/requests/{invoices}/", {"action": "close", "revision": before_words}
    )
    assert (unseen.status_code, unseen.json()["error"]) == (409, "request_changed")
    assert line_of(cast, invoices).status == "missing"
    assert post(cast, "admin", f"office/requests/{invoices}/", {"action": "close"}).status_code == 200


# A line's rounds, the ends of its files' checks, and the office's two closes ---


def test_a_line_opened_again_is_answered_only_by_what_is_sent_from_then_on(cast, jobs):
    """The office received a file, closed the line and opened it again for another
    copy; the virus check refused the replacement, and the file received before kept the line «Στάλθηκε», with no
    reminder and no notice to anyone. What was sent before the line was opened again is its history."""
    made = ask(cast, due_date=(timezone.localdate() + timedelta(days=12)).isoformat(), reminders="3")
    bank, _invoices = made["lines"]
    assert upload(cast, "owner_a", bank, "first.pdf", raw=pdf(("SYNTHETIC first",))).status_code == 201
    jobs.run("scan_document")
    closed = post(cast, "admin", f"office/requests/{bank}/", {"action": "close"})
    assert closed.status_code == 200 and closed.json()["closed_as"] == "received"
    assert post(cast, "admin", f"office/requests/{bank}/", {"action": "reopen"}).status_code == 200
    line = line_of(cast, bank)
    assert (line.status, line.document_ids, line.closed_as) == ("open", [], "")
    with tenant_context(cast.A.id):
        [first] = Document.objects.filter(id__in=line.earlier_ids)
        assert first.name == "first.pdf" and first.office_accepted
    # Both pages show it as the line's history, apart from what answers it now; so does the office's API.
    desk = row_of(page(cast, "admin", "office/asked/").content.decode(), bank)
    assert "Πριν ανοίξει ξανά: " in desk and f"documents/{first.id}/reader/" in desk
    mine = page(cast, "owner_a", its_day(12)).content.decode()
    assert "Πριν το ζητήσει ξανά το γραφείο: first.pdf" in mine and "Στάλθηκε: first.pdf" not in mine
    secret = key(cast, ["clients:read", "requests:write"])[1]

    def read():
        lines = api(secret).get(f"/api/office/clients/{AFM['A']}/").json()["requests"]
        return {row["id"]: row for row in lines}[bank]

    assert (read()["files"], read()["earlier_files"]) == ([], [{"id": str(first.id), "state": "clean"}])
    # The same file again is no new answer, as before.
    same = upload(cast, "owner_a", bank, "first.pdf", raw=pdf(("SYNTHETIC first",)))
    assert (same.status_code, same.json()["error"]) == (409, "files_already_sent")
    # The replacement is refused by the virus check: nothing sent in this round answers the line.
    bad = pdf(("SYNTHETIC replacement",)) + MALWARE_MARKER
    assert upload(cast, "owner_a", bank, "replacement.pdf", raw=bad).status_code == 201
    assert line_of(cast, bank).status == "sent"
    jobs.run("scan_document")
    line = line_of(cast, bank)
    assert (line.status, line.answered_at) == ("open", None)
    with tenant_context(cast.A.id):
        assert (
            AuditEvent.objects.filter(event="request.returned", object_id=bank).get().metadata["to"] == "open"
        )
        assert DocumentRequest.objects.get(id=made["id"]).next_reminder_at is not None  # reminded again
        assert Document.objects.get(id=first.id).office_accepted  # what was received stays received
        told = Notification.objects.filter(
            event_key__startswith=f"request:{made['id']}:returned:{bank}:", channel="inapp"
        )
        assert {n.recipient_id for n in told} >= {cast.owner_a.pk} and not any(should_cancel(n) for n in told)
    assert "δεν πέρασε τον έλεγχο ιών" in page(cast, "owner_a", its_day(12)).content.decode()
    assert [file["state"] for file in read()["files"]] == ["rejected"] and read()["status"] == "open"
    # A clean copy answers it, and only that copy is newly received at the close.
    assert upload(cast, "owner_a", bank, "third.pdf", raw=pdf(("SYNTHETIC third",))).status_code == 201
    jobs.run("scan_document")
    assert (
        post(cast, "admin", f"office/requests/{bank}/", {"action": "close"}).json()["closed_as"] == "received"
    )
    with tenant_context(cast.A.id):
        received = Document.objects.filter(office_accepted=True).values_list("name", flat=True)
        assert sorted(received) == ["first.pdf", "third.pdf"]


def test_a_close_from_a_page_that_showed_a_file_being_checked_is_refused(cast, jobs):
    """The office's page showed the file «Ελέγχεται»; the check ended, and «Κλείσιμο»
    from that page closed the line and marked received a file the page had never let the office open."""
    bank, invoices = ask(cast)["lines"]
    assert upload(cast, "owner_a", bank).status_code == 201
    desk = row_of(page(cast, "admin", "office/asked/").content.decode(), bank)
    shown = mark_of(cast, bank)
    assert "Ελέγχεται" in desk and f'name="revision" value="{shown}"' in desk
    # While a file is being checked the page offers no «Κλείσιμο» for the line, and one sent anyway is refused.
    assert 'value="close"' not in desk and 'value="drop"' in desk
    early = post(cast, "admin", f"office/requests/{bank}/", {"action": "close", "revision": shown})
    assert (early.status_code, early.json()["error"]) == (409, "request_checking")
    jobs.run("scan_document")
    stale = post(cast, "admin", f"office/requests/{bank}/", {"action": "close", "revision": shown})
    assert (stale.status_code, stale.json()["error"]) == (409, "request_changed")
    line = line_of(cast, bank)
    with tenant_context(cast.A.id):
        assert line.status == "sent"
        assert not Document.objects.filter(id__in=line.document_ids, office_accepted=True).exists()
    fresh = row_of(page(cast, "admin", "office/asked/").content.decode(), bank)
    assert 'value="close"' in fresh and "Ελέγχεται" not in fresh and f'value="{shown + 1}"' in fresh
    closed = post(cast, "admin", f"office/requests/{bank}/", {"action": "close"})
    assert closed.status_code == 200 and closed.json()["closed_as"] == "received"
    with tenant_context(cast.A.id):
        assert Document.objects.filter(id__in=line.document_ids, office_accepted=True).count() == 1
    # The office's systems read the same mark: a close of what they read before a check ended is refused too.
    secret = key(cast, ["clients:read", "requests:write"])[1]
    assert upload(cast, "owner_a", invoices, "one.pdf", raw=pdf(("SYNTHETIC one",))).status_code == 201

    def read():
        lines = api(secret).get(f"/api/office/clients/{AFM['A']}/").json()["requests"]
        return {row["id"]: row for row in lines}[invoices]

    before = read()
    assert before["files"][0]["state"] == "quarantined"
    # The client's own page is not put off by the end of a check: a second file from the page shown before it.
    client_page = revision_of(cast, invoices)
    jobs.run("scan_document")
    assert (
        upload(
            cast, "owner_a", invoices, "two.pdf", raw=pdf(("SYNTHETIC two",)), revision=client_page
        ).status_code
        == 201
    )
    jobs.run("scan_document")
    early = batch(
        secret, "requests/close", [{"afm": AFM["A"], "line": invoices, "revision": before["revision"]}]
    ).json()["results"][0]
    assert early["error"] == "request_changed" and line_of(cast, invoices).status == "sent"
    done = batch(
        secret, "requests/close", [{"afm": AFM["A"], "line": invoices, "revision": read()["revision"]}]
    ).json()["results"][0]
    assert (done["status"], done["closed_as"]) == ("closed", "received")


def test_the_office_closes_what_it_received_or_drops_what_it_needs_no_longer(cast, jobs):
    """«Κλείσιμο» closed a line whose only file was still being checked, and the
    refusal that followed left it closed with nobody told; and closing a line nobody had answered read the same as
    receiving its document. A close is of an answer; «Δεν χρειάζεται πια» receives nothing, and says so."""
    made = ask(cast)
    bank, invoices = made["lines"]
    bad = pdf(("SYNTHETIC bank",)) + MALWARE_MARKER
    assert upload(cast, "owner_a", bank, raw=bad).status_code == 201
    pending = post(cast, "admin", f"office/requests/{bank}/", {"action": "close"})
    assert (pending.status_code, pending.json()["error"]) == (409, "request_checking")
    assert "Δεν χρειάζεται πια" in pending.json()["message"] and line_of(cast, bank).status == "sent"
    jobs.run("scan_document")  # refused: the line is the client's again, and the client is told
    assert line_of(cast, bank).status == "open"
    assert notices(cast, f"request:{made['id']}:returned:{bank}:")
    # The office needs it no longer: closed with nothing received, also over a file still being checked.
    assert upload(cast, "owner_a", bank, "again.pdf", raw=pdf(("SYNTHETIC again",))).status_code == 201
    dropped = post(cast, "admin", f"office/requests/{bank}/", {"action": "drop"})
    assert dropped.status_code == 200 and dropped.json()["closed_as"] == "dropped"
    before = mark_of(cast, bank)
    jobs.run("scan_document")
    line = line_of(cast, bank)
    assert (line.status, line.closed_as, mark_of(cast, bank)) == ("closed", "dropped", before + 1)
    with tenant_context(cast.A.id):
        assert not Document.objects.filter(id__in=line.document_ids, office_accepted=True).exists()
        assert AuditEvent.objects.filter(event="request.closed", object_id=bank).get().metadata["as"] == (
            "dropped"
        )
    row = row_of(page(cast, "admin", "office/asked/").content.decode(), bank)
    assert "Δεν χρειάζεται πια</span>" in row and 'value="reopen"' in row and 'value="close"' not in row
    # The office's systems say which close they mean; without it, a line nobody answered is not closed.
    secret = key(cast, ["clients:read", "requests:write"])[1]
    lines = api(secret).get(f"/api/office/clients/{AFM['A']}/").json()["requests"]
    item = {
        "afm": AFM["A"],
        "line": invoices,
        "revision": {row["id"]: row for row in lines}[invoices]["revision"],
    }
    assert batch(secret, "requests/close", [item]).json()["results"][0]["error"] == "nothing_received"
    wrong = batch(secret, "requests/close", [{**item, "action": "SYNTHETIC"}]).json()["results"][0]
    assert wrong["error"] == "invalid_action" and line_of(cast, invoices).status == "open"
    done = batch(secret, "requests/close", [{**item, "action": "drop"}]).json()["results"][0]
    assert (done["status"], done["closed_as"]) == ("closed", "dropped")
    # «Δεν υπάρχει» is an answer: its close says so.
    other = ask(cast, lines="SYNTHETIC άλλο")["lines"][0]
    assert post(cast, "rep", f"requests/{other}/missing/", {}).status_code == 200
    assert (
        post(cast, "admin", f"office/requests/{other}/", {"action": "close"}).json()["closed_as"] == "missing"
    )


def test_notices_follow_a_line_through_a_refused_file_and_its_replacement(cast, jobs):
    """Two lines answered, one notice for both, the first answer's; the first line's file
    was refused, its notice went no more, and nobody was told of the second line's answer. And «στείλτε το ξανά»
    stayed to be sent after the client had sent a clean copy, while another line of the request was still open."""
    made = ask(
        cast,
        lines="SYNTHETIC ένα\nSYNTHETIC δύο\nSYNTHETIC τρία",
        due_date=(timezone.localdate() + timedelta(days=12)).isoformat(),
        reminders="3",
    )
    first, second, third = made["lines"]
    bad = pdf(("SYNTHETIC first",)) + MALWARE_MARKER
    assert upload(cast, "owner_a", first, "first.pdf", raw=bad).status_code == 201
    assert upload(cast, "owner_a", second, "second.pdf", raw=pdf(("SYNTHETIC second",))).status_code == 201
    assert {n.event_key.split(":")[1] for n in answers(cast)} == {first}  # one notice stands for both answers
    jobs.run("scan_document")
    assert [line_of(cast, line).status for line in (first, second, third)] == ["open", "sent", "open"]
    with tenant_context(cast.A.id):
        gone = Notification.objects.filter(event_key__startswith=f"request-answered:{first}:")
        assert {n.status for n in gone} == {"cancelled"}
        fresh = Notification.objects.filter(event_key__startswith=f"request-answered:{second}:")
        assert {n.channel for n in fresh} == {"inapp", "email"} and not any(should_cancel(n) for n in fresh)
        assert {n.recipient_id for n in fresh} == {cast.admin.pk}
        again = list(
            Notification.objects.filter(event_key__startswith=f"request:{made['id']}:returned:{first}:")
        )
        assert again and not any(should_cancel(n) for n in again)
    clean = pdf(("SYNTHETIC first clean",))
    assert upload(cast, "owner_a", first, "first-clean.pdf", raw=clean).status_code == 201
    with tenant_context(cast.A.id):
        # Sent again: nothing is left to ask of this line, though the third still waits for the client.
        assert all(should_cancel(n) for n in again)
        created = Notification.objects.filter(event_key=f"request-created:{made['id']}", channel="inapp")
        assert created and not any(should_cancel(n) for n in created)
    assert line_of(cast, third).status == "open"


def test_does_not_exist_said_before_its_time_and_person_were_kept_apart_survives_a_refused_file(cast, jobs):
    """«Δεν υπάρχει» said before these were kept had no time and person of its own
    (obligations 0011 added the two fields empty). Files sent after it and refused left its words on a line open
    again, nobody's. They are the answer's own while it stands, kept when files take its place."""
    bank, _invoices = ask(cast)["lines"]
    assert post(cast, "rep", f"requests/{bank}/missing/", {"note": "SYNTHETIC δεν το έχω"}).status_code == 200
    said_at = line_of(cast, bank).answered_at
    with tenant_context(cast.A.id):
        RequestLine.objects.filter(id=bank).update(missing_at=None, missing_by=None)  # as a row from before
    assert upload(cast, "owner_a", bank, raw=pdf() + MALWARE_MARKER).status_code == 201
    jobs.run("scan_document")
    line = line_of(cast, bank)
    rep = cast.people["rep"].pk
    assert (line.status, line.missing_by_id, line.answered_by_id) == ("missing", rep, rep)
    assert line.missing_at == line.answered_at == said_at
    assert "SYNTHETIC δεν το έχω" in row_of(page(cast, "admin", "office/asked/").content.decode(), bank)


def test_the_upgrade_gives_existing_lines_their_rounds_and_their_answers_person(cast, jobs):
    """The fixes were proved on new rows only. Lines that exist at the upgrade
    (obligations 0012): files sent before the office last opened a line again become its history, so they no longer
    answer it; «Δεν υπάρχει» keeps its time and person, also where files were sent after it."""
    from importlib import import_module

    made = ask(cast, lines="SYNTHETIC ένα\nSYNTHETIC δύο\nSYNTHETIC τρία")
    first, second, third = made["lines"]
    # Line one: a file received, closed, opened again, and a replacement sent since.
    assert upload(cast, "owner_a", first, "first.pdf", raw=pdf(("SYNTHETIC first",))).status_code == 201
    jobs.run("scan_document")
    assert post(cast, "admin", f"office/requests/{first}/", {"action": "close"}).status_code == 200
    assert post(cast, "admin", f"office/requests/{first}/", {"action": "reopen"}).status_code == 200
    assert upload(cast, "owner_a", first, "later.pdf", raw=pdf(("SYNTHETIC later",))).status_code == 201
    # Line two: «Δεν υπάρχει». Line three: «Δεν υπάρχει», then a file.
    assert post(cast, "rep", f"requests/{second}/missing/", {"note": "SYNTHETIC δύο"}).status_code == 200
    assert post(cast, "rep", f"requests/{third}/missing/", {"note": "SYNTHETIC τρία"}).status_code == 200
    said = line_of(cast, third).missing_at
    assert upload(cast, "owner_a", third, "third.pdf", raw=pdf(("SYNTHETIC third",))).status_code == 201
    with tenant_context(cast.A.id):
        old, new = (
            str(Document.objects.get(name="first.pdf").id),
            str(Document.objects.get(name="later.pdf").id),
        )
        # As the rows stood before the upgrade: one list of files, no time or person for «Δεν υπάρχει».
        RequestLine.objects.filter(id=first).update(document_ids=[old, new], earlier_ids=[])
        RequestLine.objects.update(missing_at=None, missing_by=None, checked=0)
    migration = import_module("apps.obligations.migrations.0012_request_rounds")

    def upgrade():
        # One client's pass, as the migration runs it for each inside that client's scope.
        with tenant_context(cast.A.id), connection.cursor() as cursor:
            migration.reconcile_client(cursor, cast.A.id)

    upgrade()
    rep = cast.people["rep"].pk
    one, two, three = (line_of(cast, line) for line in (first, second, third))
    assert (one.document_ids, one.earlier_ids, one.status) == ([new], [old], "sent")
    assert (two.status, two.missing_by_id, two.missing_at) == ("missing", rep, two.answered_at)
    # Files took the answer's own time since: it is that of the «Δεν υπάρχει» in the client's audit trail.
    assert (three.status, three.missing_by_id) == ("sent", rep)
    assert abs(three.missing_at - said) < timedelta(seconds=1)
    upgrade()  # run again, it changes nothing
    again = line_of(cast, first)
    assert (again.document_ids, again.earlier_ids) == ([new], [old])
    # And the line then behaves as one of this version: the replacement refused, it is the client's again.
    with tenant_context(cast.A.id):
        lock_audit_chain()
        document = Document.objects.get(id=new)
        document.scan_state = "rejected"
        document.save(update_fields=["scan_state"])
        document_requests.file_failed(document)
    assert line_of(cast, first).status == "open"


def test_an_answer_sent_again_from_its_own_page_is_the_same_answer_and_another_from_it_is_refused(cast):
    """An answer now moves the line's revision on, so its own retry after a lost reply comes from an older page.
    It is known as the answer already given before the page's age is judged; anything new from that page is not."""
    bank, invoices = ask(cast)["lines"]
    assert upload(cast, "owner_a", bank, revision=0).status_code == 201
    first = line_of(cast, bank)
    assert first.revision == 1
    assert upload(cast, "owner_a", bank, revision=0).status_code == 200  # the same file, the page of before
    again = line_of(cast, bank)
    assert (again.revision, again.document_ids, again.answered_at) == (
        1,
        first.document_ids,
        first.answered_at,
    )
    other = pdf(("SYNTHETIC another page",))
    stale = upload(cast, "rep", bank, "other.pdf", raw=other, revision=0)  # a co-worker's page from before it
    assert (stale.status_code, stale.json()["error"]) == (409, "request_changed")
    assert upload(cast, "rep", bank, "other.pdf", raw=other).status_code == 201  # the page as it is now
    assert (line_of(cast, bank).revision, len(line_of(cast, bank).document_ids)) == (2, 2)
    words = {"note": "SYNTHETIC δεν υπάρχουν", "revision": 0}
    assert post(cast, "rep", f"requests/{invoices}/missing/", words).status_code == 200
    assert (
        post(cast, "rep", f"requests/{invoices}/missing/", words).status_code == 200
    )  # the same, sent again
    assert line_of(cast, invoices).revision == 1
    changed = post(cast, "rep", f"requests/{invoices}/missing/", {**words, "note": "SYNTHETIC άλλα λόγια"})
    assert (changed.status_code, changed.json()["error"]) == (409, "request_changed")


# Files the virus check refuses settle nothing, and take nobody's words ------------------------------------------


def test_a_refused_file_returns_the_line_to_what_was_said_before_with_its_words(cast, jobs):
    """One person said «Δεν υπάρχει» and why, another sent a file the virus check refused.
    The explanation was gone, the line stayed «Στάλθηκε», and nobody was reminded or told."""
    bank, _invoices = ask(cast)["lines"]
    note = "SYNTHETIC το εκκαθαριστικό βγαίνει την Παρασκευή"
    assert post(cast, "rep", f"requests/{bank}/missing/", {"note": note}).status_code == 200
    said = line_of(cast, bank)
    assert upload(cast, "owner_a", bank, raw=pdf() + MALWARE_MARKER).status_code == 201
    # While the file is checked the words stay where they were, and the line is nobody's to act on.
    line = line_of(cast, bank)
    assert (line.status, line.missing_at, line.missing_by_id) == (
        "sent",
        said.answered_at,
        cast.people["rep"].pk,
    )
    desk = page(cast, "admin", "office/asked/").content.decode()
    assert f"Ο πελάτης: {note}" in desk and "</svg>Ελέγχεται</span>" in desk
    jobs.run("scan_document")
    line = line_of(cast, bank)
    assert (line.status, line.answered_at, line.answered_by_id) == (
        "missing",
        said.answered_at,
        said.answered_by_id,
    )
    assert line.revision == said.revision + 2  # the files, then their refusal: older pages are refused
    desk = page(cast, "admin", "office/asked/").content.decode()
    assert f"Ο πελάτης: {note}" in desk and "bank.pdf · Μπλοκαρίστηκε (ιός)" in desk
    assert "</svg>Δεν υπάρχει</span>" in desk and "</svg>Στάλθηκε</span>" not in desk
    # Each still reads whose words they are, though another person answered after.
    assert f"Η σημείωσή σας: {note}" in page(cast, "rep", "").content.decode()
    assert f"Σημείωση από άλλον της επιχείρησης: {note}" in page(cast, "owner_a", "").content.decode()
    # It is answered, for the office to close, and nobody is reminded. But whoever sent the file had read that it
    # reached the office: the client's people are told that it did not.
    from apps.obligations.document_requests import RETURNED_NOTICE

    told = notices(cast, "request:")
    assert {n.event_key for n in told} == {f"request:{line.request_id}:returned:{bank}:r{line.revision}"}
    assert {n.recipient_id for n in told} == {cast.owner_a.pk, cast.people["rep"].pk}
    assert {n.action_text for n in told} == {RETURNED_NOTICE}
    with tenant_context(cast.A.id):
        assert not any(should_cancel(n) for n in told)  # it stands while the line stands «Δεν υπάρχει»
    with tenant_context(cast.A.id):
        assert list(
            AuditEvent.objects.filter(event="request.returned", object_id=bank).values_list(
                "metadata__to", flat=True
            )
        ) == ["missing"]
    # Once the office closes the line, a notice of it still waiting is not sent any more.
    assert (
        post(cast, "admin", f"office/requests/{bank}/", {"action": "close"}).json()["closed_as"] == "missing"
    )
    with tenant_context(cast.A.id):
        assert all(should_cancel(n) for n in told)


def test_a_line_left_sent_with_only_refused_files_is_not_received_and_goes_back_to_the_client(
    cast, jobs, monkeypatch
):
    """Lines whose only file the virus check had refused before the rule of F9
    (the upgrade) kept standing «Στάλθηκε»: counted as answered, offered «Κλείσιμο», closed as received with
    nothing the office could open, and the client never asked again. «Κλείσιμο» needs a file that passed the
    check, and the sweep sends such a line back as a refusal does today."""
    import io
    from apps.obligations.document_requests import NOTHING_CLEAN, RETURNED_NOTICE

    titles = ["refused", "missing", "gone", "checking"]
    made = ask(cast, lines="\n".join(f"SYNTHETIC {title}" for title in titles))
    line = dict(zip(titles, made["lines"]))
    late_item, (late,) = asked(cast, due_date=(timezone.localdate() + timedelta(days=2)).isoformat())
    secret = key(cast)[1]

    def stand(title, state, **more):
        """The line's file as a check from before the rule left it: its state set, the line untouched."""
        with tenant_context(cast.A.id):
            lock_audit_chain()
            ids = RequestLine.objects.get(id=line.get(title, title)).document_ids
            Document.objects.filter(id__in=ids).update(scan_state=state, **more)

    assert (
        post(
            cast, "rep", f"requests/{line['missing']}/missing/", {"note": "SYNTHETIC βγαίνει αύριο"}
        ).status_code
        == 200
    )
    for title in titles:
        assert (
            upload(cast, "owner_a", line[title], f"{title}.pdf", raw=pdf((f"SYNTHETIC {title}",))).status_code
            == 201
        )
    assert upload(cast, "owner_a", late.id, "late.pdf", raw=pdf(("SYNTHETIC late",))).status_code == 201
    jobs.waiting.clear()  # no check runs from here: each file is left as the earlier version left it
    stand("refused", "rejected", scan_detail="SYNTHETIC")
    stand("missing", "rejected", scan_detail="SYNTHETIC")
    stand(str(late.id), "rejected", scan_detail="SYNTHETIC")
    stand("gone", "clean", purged_at=timezone.now())  # received, and its days on the server are over
    before = {title: line_of(cast, ident) for title, ident in line.items()}
    assert {row.status for row in before.values()} == {"sent"}

    # Before any sweep: the page offers no «Κλείσιμο» for what holds nothing, and the act itself is refused.
    desk = page(cast, "admin", "office/asked/").content.decode()
    offered = {title: 'value="close"' in row_of(desk, ident) for title, ident in line.items()}
    assert offered == {"refused": False, "missing": False, "gone": True, "checking": False}
    for title in ("refused", "missing"):
        refused = post(cast, "admin", f"office/requests/{line[title]}/", {"action": "close"})
        assert (refused.status_code, refused.json()["error"], refused.json()["message"]) == (
            409,
            "nothing_received",
            NOTHING_CLEAN,
        )
    by_key = batch(
        secret,
        "requests/close",
        [{"afm": cast.A.afm, "line": line["refused"], "revision": mark_of(cast, line["refused"])}],
    ).json()["results"][0]
    assert by_key["error"] == "nothing_received", by_key
    with tenant_context(cast.A.id):
        assert not Document.objects.filter(office_accepted=True).exists()

    def swept():
        call_command("sweep", business=[str(cast.A.id)], stdout=io.StringIO(), stderr=io.StringIO())
        return {title: line_of(cast, ident) for title, ident in line.items()}

    with monkeypatch.context() as clock:
        clock.setattr(
            timezone, "now", lambda: late_item.due_at + timedelta(minutes=5)
        )  # the dated request is past
        after = swept()
    assert {title: row.status for title, row in after.items()} == {
        "refused": "open",
        "missing": "missing",
        "gone": "sent",
        "checking": "sent",
    }
    for title in ("refused", "missing"):
        assert after[title].revision == before[title].revision + 1  # a page from before is refused
    assert (after["refused"].answered_at, after["refused"].answered_by_id) == (None, None)
    assert after["missing"].answered_by_id == cast.people["rep"].pk  # «Δεν υπάρχει», as its person said it
    assert after["gone"].revision == before["gone"].revision
    assert line_of(cast, late.id).status == "open"
    told = {
        n.event_key: n
        for n in notices(cast, "request:")
        if ":returned:" in n.event_key or ":lapsed:" in n.event_key
    }
    # The client's people are told to send again for the lines of the request with no date passed; of the dated one
    # only the office is told, as of a lapse.
    assert set(told) == {
        f"request:{made['id']}:returned:{line['refused']}:r{after['refused'].revision}",
        f"request:{made['id']}:returned:{line['missing']}:r{after['missing'].revision}",
        f"request:{late_item.id}:lapsed:{late.id}:r{line_of(cast, late.id).revision}",
    }
    assert {n.action_text for key_, n in told.items() if ":returned:" in key_} == {RETURNED_NOTICE}
    assert {n.action_text for key_, n in told.items() if ":lapsed:" in key_} == {LAPSED_NOTICE}
    with tenant_context(cast.A.id):
        returned = list(
            AuditEvent.objects.filter(event="request.returned")
            .order_by("sequence")
            .values_list("object_id", "metadata__to")
        )
    assert sorted(returned) == sorted(
        [(line["refused"], "open"), (line["missing"], "missing"), (str(late.id), "open")]
    )
    # The client's page asks for the document again, with the form to send it (the refused file itself left the
    # server in the same sweep, as every refused file does); the office's page shows the line as waiting.
    card = page(cast, "owner_a", "").content.decode().split(f'id="request-{line["refused"]}"', 1)[1]
    card = card.split("</article>", 1)[0]
    assert "Χρειάζεται ενέργεια" in card
    assert f'name="revision" value="{after["refused"].revision}"><label class="drop"' in card
    desk = page(cast, "admin", "office/asked/").content.decode()
    assert "</svg>Στάλθηκε</span>" not in row_of(desk, line["refused"])
    assert 'value="close"' not in row_of(desk, line["refused"])
    # A second sweep finds nothing more to send back, and tells nobody again.
    sent_so_far = len(notices(cast, "request:"))
    again = swept()
    assert {title: (row.status, row.revision) for title, row in again.items()} == {
        title: (row.status, row.revision) for title, row in after.items()
    }
    assert len(notices(cast, "request:")) == sent_so_far
    # What the office did receive, though its days on the server are over, it still closes as received.
    closed = post(cast, "admin", f"office/requests/{line['gone']}/", {"action": "close"})
    assert closed.status_code == 200 and closed.json()["closed_as"] == "received"


def test_a_clean_file_after_does_not_exist_keeps_the_words_for_their_own_thirty_days(cast, jobs):
    """The words stay readable beside the file that came after them, and leave 30 days after they were said: the
    later answer does not keep them longer."""
    bank, invoices = ask(cast)["lines"]
    note = "SYNTHETIC το ζήτησα από την τράπεζα"
    for line in (bank, invoices):
        assert post(cast, "rep", f"requests/{line}/missing/", {"note": note}).status_code == 200
    assert upload(cast, "owner_a", bank).status_code == 201
    jobs.run("scan_document")
    line = line_of(cast, bank)
    assert (line.status, line.missing_by_id, line.answered_by_id) == (
        "sent",
        cast.people["rep"].pk,
        cast.owner_a.pk,
    )
    desk = page(cast, "admin", "office/asked/").content.decode()
    assert (
        desk.count(f"Ο πελάτης: {note}") == 2 and "bank.pdf</a>" in desk and "</svg>Στάλθηκε</span>" in desk
    )
    assert f"Η σημείωσή σας: {note}" in page(cast, "rep", "").content.decode()
    with tenant_context(cast.A.id):
        lock_audit_chain()
        now = timezone.now()
        RequestLine.objects.filter(id=bank).update(missing_at=now - timedelta(days=30, minutes=1))
        RequestLine.objects.filter(id=invoices).update(missing_at=now - timedelta(days=29))
        document_requests.lapse(now)
        assert (
            not RequestLine.objects.get(id=bank).answer_enc
            and RequestLine.objects.get(id=bank).status == "sent"
        )
        assert RequestLine.objects.get(id=invoices).answer_enc  # said later: kept its own time


def test_a_refused_file_on_an_open_line_returns_it_to_the_client_who_is_told_and_reminded(
    cast, jobs, monkeypatch
):
    """With nothing usable and nothing said before, the line is the client's again: told at once, shown what
    failed, counted as waiting, and reminded on the request's days."""
    from apps.obligations.document_requests import RETURNED_NOTICE

    made = ask(cast, due_date=(timezone.localdate() + timedelta(days=12)).isoformat(), reminders="3")
    bank, _invoices = made["lines"]
    assert upload(cast, "owner_a", bank, raw=pdf() + MALWARE_MARKER).status_code == 201
    jobs.run("scan_document")
    line = line_of(cast, bank)
    assert (line.status, line.answered_at, line.answered_by_id, line.revision) == ("open", None, None, 2)
    told = notices(cast, f"request:{made['id']}:returned:{bank}:r2")
    assert {n.recipient_id for n in told} == {cast.owner_a.pk, cast.people["rep"].pk}
    assert {n.action_text for n in told} == {RETURNED_NOTICE}
    with tenant_context(cast.A.id):
        assert not any(should_cancel(n) for n in told)
    client = page(cast, "owner_a", its_day(12)).content.decode()
    assert "Στάλθηκε: bank.pdf · Μπλοκαρίστηκε (ιός)" in client and "δεν πέρασε τον έλεγχο ιών" in client
    assert 'name="revision" value="2"><label class="drop"' in client  # and a form to send it again
    desk = page(cast, "admin", "office/asked/").content.decode()
    assert "bank.pdf · Μπλοκαρίστηκε (ιός)" in desk and "</svg>Στάλθηκε</span>" not in desk
    office = cast.client("admin").get("/office/").content.decode()
    assert "απαντημένο έγγραφο" not in office and "2 έγγραφα σε αναμονή" in office
    with tenant_context(cast.A.id):
        item = DocumentRequest.objects.get(id=made["id"])
        assert item.next_reminder_at > timezone.now() + timedelta(hours=12)
    with monkeypatch.context() as clock:
        clock.setattr(timezone, "now", lambda: item.next_reminder_at + timedelta(minutes=1))
        assert sweep(cast) > 0
    assert any(n.event_key.startswith(f"request:{made['id']}:d") for n in notices(cast, "request:"))
    # Sent again, clean: answered, and the notice of the return is not sent any more.
    assert upload(cast, "owner_a", bank, "bank-again.pdf", raw=pdf(("SYNTHETIC again",))).status_code == 201
    jobs.run("scan_document")
    assert line_of(cast, bank).status == "sent"
    assert post(cast, "rep", f"requests/{_invoices}/missing/", {}).status_code == 200
    with tenant_context(cast.A.id):
        assert all(should_cancel(n) for n in told)  # no line waits for the client


def test_a_file_refused_after_the_requests_date_is_told_to_the_office_and_never_to_the_client(
    cast, jobs, monkeypatch
):
    """The lapse pass saw the line answered while its file was still being checked; refused after the date, the
    line is with the client again, who is not written to after a date: the office is told, as for a lapse."""
    item, (line,) = asked(
        cast, due_date=(timezone.localdate() + timedelta(days=2)).isoformat(), reminders="1"
    )
    assert upload(cast, "owner_a", line.id, raw=pdf() + MALWARE_MARKER).status_code == 201
    with monkeypatch.context() as clock:
        clock.setattr(timezone, "now", lambda: item.due_at + timedelta(minutes=5))
        sweep(cast)
        assert [n for n in notices(cast, "request:") if "lapsed" in n.event_key] == []  # nothing looked open
        jobs.run("scan_document")
        told = notices(cast, "request:")
        assert {n.event_key for n in told} == {f"request:{item.id}:lapsed:{line.id}:r2"}
        assert sorted({n.recipient_id for n in told}) == sorted([cast.admin.pk, cast.people["clerk"].pk])
        assert {n.action_text for n in told} == {LAPSED_NOTICE}
        with tenant_context(cast.A.id):
            assert not any(should_cancel(n) for n in told)
    assert line_of(cast, line.id).status == "open"


def test_one_usable_file_among_those_sent_keeps_the_line_answered_and_only_it_is_received(cast, jobs):
    """A refused file leaves the line's other files as they are, and one clean file keeps it answered."""
    bank, _invoices = ask(cast)["lines"]
    sent = upload(cast, "owner_a", bank, "bad.pdf", raw=pdf() + MALWARE_MARKER, more=["good.pdf"])
    assert sent.status_code == 201
    jobs.run("scan_document")
    line = line_of(cast, bank)
    assert (line.status, line.revision, len(line.document_ids)) == ("sent", 1, 2)
    desk = page(cast, "admin", "office/asked/").content.decode()
    assert (
        "bad.pdf · Μπλοκαρίστηκε (ιός)" in desk and "good.pdf</a>" in desk and "</svg>Στάλθηκε</span>" in desk
    )
    assert "1 έγγραφο απαντήθηκε" in page(cast, "admin", "office/").content.decode()
    assert notices(cast, "request:") == []
    assert post(cast, "admin", f"office/requests/{bank}/", {"action": "close"}).status_code == 200
    with tenant_context(cast.A.id):
        files = {d.name: d.office_accepted for d in Document.objects.filter(id__in=line.document_ids)}
    assert files == {"bad.pdf": False, "good.pdf": True}


def test_a_check_that_stopped_for_good_returns_the_line_as_a_refusal_does(cast):
    """A file the scan died on three times never opens: its line is not answered by it either."""
    from apps.documents.services import SCAN_DEATHS, scan_interrupted

    made = ask(cast)
    bank = made["lines"][0]
    assert upload(cast, "owner_a", bank).status_code == 201
    with tenant_context(cast.A.id):
        lock_audit_chain()
        stopped = Document.objects.get(name="bank.pdf")
        for _ in range(SCAN_DEATHS):
            scan_interrupted(stopped.id)
    line = line_of(cast, bank)
    assert (line.status, line.revision) == ("open", 2)
    assert (
        len(notices(cast, f"request:{made['id']}:returned:{bank}:r2")) == 2
    )  # the owner and the representative
    client = page(cast, "owner_a", "").content.decode()
    assert "Στάλθηκε: bank.pdf · Ο έλεγχος ιών σταμάτησε· στείλτε το ξανά" in client
    assert "δεν πέρασε τον έλεγχο ιών" in client


def test_a_requested_document_line_cannot_stand_on_another_clients_request(cast):
    """A line was linked to its request by the request's id alone; the
    database now holds the two to one client, as every other link between a client's rows."""
    from django.db import IntegrityError, transaction

    with tenant_context(cast.B.id):
        other = DocumentRequest.objects.create()
    held = pytest.raises(IntegrityError, match="tenantfk_obligations_requestline_request")
    with tenant_context(cast.A.id), held, transaction.atomic():
        RequestLine.objects.create(request_id=other.id, title="SYNTHETIC line on another client's request")
    with tenant_context(cast.A.id):
        own = DocumentRequest.objects.create()
        assert RequestLine.objects.create(request_id=own.id, title="SYNTHETIC own line").request_id == own.id


def test_rolling_back_request_rounds_migration_restores_earlier_document_links(cast):
    """Migration obligations/0012 moves earlier-round files from document_ids to
    earlier_ids. Rolling back must restore those links into document_ids before RemoveField drops earlier_ids."""
    from importlib import import_module
    from django.db import connection

    bank, _ = ask(cast)["lines"]
    assert upload(cast, "owner_a", bank, "round1.pdf", raw=pdf() + b"\n% round1").status_code == 201
    round1_id = line_of(cast, bank).document_ids[0]
    assert post(cast, "admin", f"office/requests/{bank}/", {"action": "reopen"}).status_code == 200
    assert upload(cast, "owner_a", bank, "round2.pdf", raw=pdf() + b"\n% round2").status_code == 201
    line = line_of(cast, bank)
    round2_id = line.document_ids[0]
    assert line.earlier_ids == [round1_id] and line.document_ids == [round2_id]

    migration = import_module("apps.obligations.migrations.0012_request_rounds")
    with tenant_context(cast.A.id), connection.cursor() as cursor:
        migration.restore_client(cursor, cast.A.id)
    restored = line_of(cast, bank)
    assert restored.document_ids == [round1_id, round2_id]
    # Forward migration cleanly separates them again on re-apply.
    with tenant_context(cast.A.id), connection.cursor() as cursor:
        RequestLine.objects.filter(id=bank).update(earlier_ids=[])
        migration.reconcile_client(cursor, cast.A.id)
    again = line_of(cast, bank)
    assert again.earlier_ids == [round1_id] and again.document_ids == [round2_id]
