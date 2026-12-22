"""UNOPENED-01..12: the office sees which of its files, in
«Από το γραφείο» and the bank folder, nobody at the client has opened, read or downloaded yet: counted per client on
its start page, listed on the client's office page with «Διαθέσιμο έως» and the days left, soonest first, and given to
its agent through the office API and the connector; one leaving within 5 days makes its client need the office. Only
the client's own people open a file: the office and its assistant never do. Nothing is sent to the client. Synthetic
data only."""

import io
import re
from datetime import datetime, time, timedelta
from urllib.parse import urlsplit
import pytest
from django.core import mail
from django.core.management import call_command
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from apps.audit.services import lock_audit_chain
from apps.businesses.models import Membership
from apps.documents import unopened
from apps.documents.models import Document
from apps.documents.services import FOLDER_DAYS
from apps.notifications.models import Notification
from apps.publishing.models import Version
from core import digest
from core.digest import refresh
from core.tenancy import tenant_context
from tests.rules.test_office_api import api, give_payroll, key
from tests.rules.test_deadlines import at
from tests.rules.test_office_mcp import call, connector, through_django
from tests.support.acts import page, post, send
from tests.support.ceremony import JSON
from tests.support.content import Office, report, stored, wav
from tests.support.world import AFM
from tools import office_mcp

MP4 = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64  # the signature check reads "ftyp"; nothing plays


def sent(business, title, days_ago=0, bank=False, right="reports"):
    """A report the office published `days_ago` days ago, in «Από το γραφείο» or, with `bank`, the bank folder."""
    version = report(business, title=title, right=right)
    then = timezone.now()
    if days_ago:
        # At noon in Greek time, so «Λήγει σε N ημέρες» holds at any hour of the run, a clock change in between
        # included: 30 x 24 hours from just after midnight end the day before once the clocks go back.
        day = timezone.localdate() - timedelta(days=days_ago)
        then = timezone.make_aware(datetime.combine(day, time(12)))
    with tenant_context(business.id):
        Document.objects.filter(id=version.document_id).update(
            created_at=then, relay_from=then, kind="bank" if bank else "report"
        )
    return version


def video_of(business, version):
    """The report's approved walkthrough video, on its page and in «Από το γραφείο»."""
    video = stored(business, "walkthrough.mp4", MP4, source="worker", published=True, right="reports")
    assert video.mime == "video/mp4"
    with tenant_context(business.id):
        Version.objects.filter(id=version.id).update(video=video)
    return video


def leaves(business, version):
    """When the server lets the file go: 30 days from its publication."""
    with tenant_context(business.id):
        return Document.objects.get(id=version.document_id).relay_from + timedelta(days=FOLDER_DAYS)


def counted(*businesses):
    """The office's numbers counted again, as after a change through a client's pages (the fixtures write directly)."""
    for business in businesses:
        with tenant_context(business.id):
            lock_audit_chain()
            refresh()


def row(cast, who, business):
    rows = cast.client(who).get("/office/", headers=JSON).json()["clients"]
    return next(item for item in rows if item["id"] == str(business.id))


def section(cast, who, business):
    """The «Δεν τα άνοιξε ακόμη ο πελάτης» card of the client's office page."""
    response = cast.client(who).get(cast.page(business, "office/"))
    assert response.status_code == 200
    content = response.content.decode()
    start = content.index('id="unopened"')
    return content[start : content.index("</section>", start)]


# UNOPENED-01: the start page counts them, the client's page lists them soonest first, the client is told nothing ----


def test_the_start_page_counts_the_files_nobody_opened_and_the_clients_page_lists_them_soonest_first(cast):
    with tenant_context(cast.A.id):
        notices = Notification.objects.count()
    sent(cast.A, "SYNTHETIC Σεπτέμβριος")
    closing = sent(cast.A, "SYNTHETIC Ιούλιος", days_ago=FOLDER_DAYS - 3)
    sent(cast.A, "SYNTHETIC για την τράπεζα", days_ago=10, bank=True)
    counted(cast.A, cast.B)
    assert (row(cast, "admin", cast.A)["unopened"], row(cast, "admin", cast.B)["unopened"]) == (3, 0)
    start = cast.client("admin").get("/office/").content.decode()
    assert (
        "3 δεν ανοίχτηκαν" in start
        and "το πρώτο λήγει σε 3 ημέρες" in start
        and "αρχεία δεν ανοίχτηκαν" in start
    )
    assert f'href="/b/{cast.A.id}/office/#unopened"' in start
    card = section(cast, "admin", cast.A)
    titles = ["SYNTHETIC Ιούλιος", "SYNTHETIC για την τράπεζα", "SYNTHETIC Σεπτέμβριος"]
    assert [card.index(title) for title in titles] == sorted(card.index(title) for title in titles)
    until = timezone.localtime(leaves(cast.A, closing)).strftime("%d/%m/%Y")
    assert (
        "Δεν τα άνοιξε ακόμη ο πελάτης" in card
        and f"Διαθέσιμο έως {until}" in card
        and "Λήγει σε 3 ημέρες" in card
    )
    assert "Τράπεζα" in card and "Από το γραφείο" in card
    with tenant_context(cast.A.id):  # nothing reaches the client: the office decides whether to call
        assert Notification.objects.count() == notices
    assert mail.outbox == []
    sent(cast.B, "SYNTHETIC μόνο ένα", days_ago=FOLDER_DAYS - 1)
    counted(cast.B)
    start = cast.client("admin").get("/office/").content.decode()
    assert "1 δεν ανοίχτηκε" in start and ">λήγει αύριο<" in start


def test_a_file_the_office_publishes_is_counted_at_once(cast, jobs, monkeypatch):
    counted(cast.A)
    assert row(cast, "admin", cast.A)["unopened"] == 0
    item = Office(cast, jobs, monkeypatch, auto=True).through(
        f"AFM {cast.A.afm} period 2026-09 SYNTHETIC".encode()
    )
    assert item.status == "published", item.script_checks
    assert row(cast, "admin", cast.A)["unopened"] == 1


# UNOPENED-02: opened, read or downloaded by one of the client's people, and counted again at once --------------------


@pytest.mark.parametrize("how", ["view", "download", "read", "zip"])
def test_a_file_is_opened_once_one_of_the_clients_people_opens_reads_or_downloads_it(cast, how):
    version = sent(cast.A, "SYNTHETIC Σεπτέμβριος")
    sent(cast.A, "SYNTHETIC Αύγουστος")
    counted(cast.A)
    assert row(cast, "admin", cast.A)["unopened"] == 2
    document = str(version.document_id)
    answer = {
        "view": lambda: page(cast, "rep", f"documents/{document}/view/"),
        "download": lambda: page(cast, "rep", f"documents/{document}/download/"),
        "read": lambda: page(cast, "rep", f"numbers/{version.id}/"),
        "zip": lambda: post(cast, "rep", "documents/bank-pack/", {"ids": [document]}),
    }[how]()
    assert answer.status_code == 200, answer.content[:300]
    assert row(cast, "admin", cast.A)["unopened"] == 1  # without waiting for the sweep
    card = section(cast, "admin", cast.A)
    assert "SYNTHETIC Αύγουστος" in card and "SYNTHETIC Σεπτέμβριος" not in card


# UNOPENED-03: the office and its assistant never open a file for the client ----------------------------------------


def test_the_office_and_its_assistant_opening_a_file_never_count(cast):
    _item, secret = key(cast)
    version = sent(cast.A, "SYNTHETIC Σεπτέμβριος")
    counted(cast.A)
    for who in ("admin", "clerk"):
        assert page(cast, who, f"documents/{version.document_id}/view/").status_code == 200
        assert page(cast, who, f"documents/{version.document_id}/download/").status_code == 200
        assert page(cast, who, f"numbers/{version.id}/").status_code == 200
    assert api(secret).get(f"/api/office/clients/{AFM['A']}/files/{version.document_id}/").status_code == 200
    counted(cast.A)
    assert row(cast, "admin", cast.A)["unopened"] == 1
    assert api(secret).get("/api/office/clients/").json()["clients"][0]["unopened"]["count"] == 1


# UNOPENED-04: each member of staff counts and sees only the files their rights open ---------------------------------


def test_each_member_of_staff_counts_only_the_files_they_may_open(cast):
    sent(cast.A, "SYNTHETIC μισθοδοσία", right="payroll")
    carried = sent(cast.A, "SYNTHETIC σε μήνυμα μισθοδοσίας")
    send(
        cast,
        "admin",
        "SYNTHETIC για τη μισθοδοσία",
        document_id=str(carried.document_id),
        required_right="payroll",
    )
    sent(cast.A, "SYNTHETIC Σεπτέμβριος")
    counted(cast.A)
    assert (row(cast, "admin", cast.A)["unopened"], row(cast, "clerk", cast.A)["unopened"]) == (3, 1)
    card = section(cast, "clerk", cast.A)
    assert "SYNTHETIC Σεπτέμβριος" in card and "μισθοδοσία" not in card


# UNOPENED-05: only the office's files still on the server, each once, in its newest version -------------------------


def test_files_gone_withdrawn_corrected_or_not_from_the_office_are_not_counted(cast):
    sent(cast.A, "SYNTHETIC kept")
    sent(
        cast.A, "SYNTHETIC past its days", days_ago=FOLDER_DAYS + 1
    )  # on the server until the sweep's next pass
    withdrawn = sent(cast.A, "SYNTHETIC withdrawn")
    first = sent(cast.A, "SYNTHETIC v1")
    report(cast.A, title="SYNTHETIC v2", deliverable=first.deliverable, number=2)
    with tenant_context(cast.A.id):
        Version.objects.filter(id=first.id).update(status="superseded")
    stored(cast.A, "SYNTHETIC-invoice.txt", source="client", uploaded_by=cast.owner_a)
    stored(cast.A, "voice-note.wav", wav(), published=True, source="staff", right="documents")
    taken = post(cast, "admin", f"office/versions/{withdrawn.id}/withdraw/", {"note": "SYNTHETIC by mistake"})
    assert taken.status_code == 200, taken.content
    assert row(cast, "admin", cast.A)["unopened"] == 3  # counted again by the withdrawal itself
    with tenant_context(cast.A.id):
        assert sorted(item.title for item in unopened.files()) == [
            "SYNTHETIC kept",
            "SYNTHETIC past its days",
            "SYNTHETIC v2",
        ]
    call_command("sweep", business=[str(cast.A.id)], stdout=io.StringIO(), stderr=io.StringIO())
    assert row(cast, "admin", cast.A)["unopened"] == 2  # its 30 days ended, and the sweep counted again
    card = section(cast, "admin", cast.A)
    assert "SYNTHETIC kept" in card and "SYNTHETIC v2" in card and "SYNTHETIC past its days" not in card


# UNOPENED-06: the office API, per client and for one client
# -----------------------------------------------------------


def test_the_api_gives_each_client_its_count_and_one_client_its_list_soonest_first(cast, monkeypatch):
    _item, secret = key(cast, ["clients:read"])
    closing = sent(cast.A, "SYNTHETIC Ιούλιος", days_ago=FOLDER_DAYS - 3)
    sent(cast.A, "SYNTHETIC Σεπτέμβριος")
    counted(cast.A, cast.B)
    listed = {
        item["afm"]: item["unopened"] for item in api(secret).get("/api/office/clients/").json()["clients"]
    }
    assert listed[AFM["A"]] == {"count": 2, "days_left": 3, "until": leaves(cast.A, closing).isoformat()}
    assert listed[AFM["B"]] == {"count": 0, "days_left": None, "until": None}
    shown = api(secret).get(f"/api/office/clients/{AFM['A']}/").json()
    assert [item["title"] for item in shown["unopened"]] == ["SYNTHETIC Ιούλιος", "SYNTHETIC Σεπτέμβριος"]
    first = shown["unopened"][0]
    assert set(first) == {"id", "title", "shelf", "period", "published_at", "available_until", "days_left"}
    assert (first["id"], first["shelf"], first["period"], first["days_left"]) == (
        str(closing.document_id),
        "folder",
        "2026-09",
        3,
    )
    assert first["available_until"] == leaves(cast.A, closing).isoformat() and shown["unopened_count"] == 2
    monkeypatch.setattr(unopened, "MOST", 1)  # a bounded list says how many there are in all
    shown = api(secret).get(f"/api/office/clients/{AFM['A']}/").json()
    assert len(shown["unopened"]) == 1 and shown["unopened_count"] == 2


# UNOPENED-07: the agent connector, across clients, soonest to leave first, bounded ----------------------------------


def test_the_agent_lists_the_files_nobody_opened_across_clients_soonest_first(cast):
    sent(cast.A, "SYNTHETIC A in 20 days", days_ago=FOLDER_DAYS - 20)
    sent(cast.A, "SYNTHETIC A in 3 days", days_ago=FOLDER_DAYS - 3)
    sent(cast.B, "SYNTHETIC B in 1 day", days_ago=FOLDER_DAYS - 1)
    paths = []

    def recorded(method, url, body, headers):
        paths.append(urlsplit(url).path)
        return through_django(method, url, body, headers)

    agent = office_mcp.Api("https://app.example.test", key(cast, ["clients:read"])[1], recorded)
    counted(cast.A, cast.B)
    tools = office_mcp.handle(agent, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
    assert "unopened_files" in {tool["name"] for tool in tools}
    listed, _ = call(agent, "list_clients")
    assert {item["afm"]: item["unopened"]["count"] for item in listed["clients"]} == {
        AFM["A"]: 2,
        AFM["B"]: 1,
    }
    status, _ = call(agent, "client_status", {"afm": AFM["A"]})
    assert [item["days_left"] for item in status["unopened"]] == [3, 20]
    found, failed = call(agent, "unopened_files")
    assert not failed and not found["more"] and found["clients"] == 2
    assert [(item["afm"], item["days_left"]) for item in found["files"]] == [
        (AFM["B"], 1),
        (AFM["A"], 3),
        (AFM["A"], 20),
    ]
    assert (
        found["files"][0]["client"] == "SYNTHETIC Beta"
        and found["files"][0]["title"] == "SYNTHETIC B in 1 day"
    )
    paths.clear()
    first, _ = call(agent, "unopened_files", {"limit": 1})
    assert [item["afm"] for item in first["files"]] == [AFM["B"]] and first["more"]
    assert paths == ["/api/office/clients/", f"/api/office/clients/{AFM['B']}/"]  # only the client it needed
    soon, _ = call(agent, "unopened_files", {"within_days": 5})
    assert [item["days_left"] for item in soon["files"]] == [1, 3] and not soon["more"]
    for wrong in ({"limit": 0}, {"limit": 101}, {"limit": "5"}, {"within_days": 31}):
        text, failed = call(agent, "unopened_files", wrong)
        assert failed and "`" in text, wrong


def test_the_agent_is_told_more_wait_when_a_clients_own_list_stops_short(cast, monkeypatch):
    """A client's status lists 100 files at most: the agent visiting only that client still hears that more wait."""
    sent(cast.A, "SYNTHETIC first", days_ago=FOLDER_DAYS - 2)
    sent(cast.A, "SYNTHETIC second", days_ago=FOLDER_DAYS - 10)
    counted(cast.A, cast.B)
    agent = office_mcp.Api("https://app.example.test", key(cast, ["clients:read"])[1], through_django)
    monkeypatch.setattr(unopened, "MOST", 1)  # the client's list stops at its first file
    for arguments in ({}, {"limit": 1}):
        found, failed = call(agent, "unopened_files", arguments)
        assert not failed and found["clients"] == 1
        assert [item["title"] for item in found["files"]] == ["SYNTHETIC first"] and found["more"], arguments
    soon, _ = call(agent, "unopened_files", {"within_days": 1})
    assert soon == {"files": [], "more": False, "clients": 0}


# UNOPENED-08: built for 500 clients: the same few queries however many files and openings a client has --------------


def test_counting_a_client_reads_as_much_for_one_file_as_for_twelve(cast):
    def queries():
        with tenant_context(cast.A.id), CaptureQueriesContext(connection) as captured:
            unopened.files()
        return len(captured)

    sent(cast.A, "SYNTHETIC 0")
    few = queries()
    made = [sent(cast.A, f"SYNTHETIC {n}", bank=bool(n % 3)) for n in range(1, 12)]
    for version in made[::2]:
        assert page(cast, "rep", f"documents/{version.document_id}/view/").status_code == 200
    assert (
        post(
            cast, "rep", "documents/bank-pack/", {"ids": [str(made[1].document_id)], "shelf": "bank"}
        ).status_code
        == 200
    )
    assert queries() == few
    with tenant_context(cast.A.id):
        assert len(unopened.files()) == 12 - 6 - 1


# UNOPENED-09: a report's video is a file of its own, as private as its report, opened only when played --------------


def test_a_reports_video_stays_unopened_when_its_report_is_read_and_until_it_is_played(cast):
    version = sent(cast.A, "SYNTHETIC Σεπτέμβριος")
    video = video_of(cast.A, version)
    counted(cast.A)
    assert row(cast, "admin", cast.A)["unopened"] == 2
    assert "Βίντεο: SYNTHETIC Σεπτέμβριος" in section(cast, "admin", cast.A)
    assert (
        "Βίντεο: SYNTHETIC Σεπτέμβριος" in page(cast, "rep", "documents/").content.decode()
    )  # the folder's title
    read = page(cast, "rep", f"numbers/{version.id}/")
    assert read.status_code == 200
    # The browser asks for the video only when it is played: reading the report opens the report alone.
    assert (
        f'<video controls preload="none" src="/b/{cast.A.id}/documents/{video.id}/view/"'
        in read.content.decode()
    )
    assert row(cast, "admin", cast.A)["unopened"] == 1
    assert "Βίντεο: SYNTHETIC Σεπτέμβριος" in section(cast, "admin", cast.A)
    # The video's own page from the folder asked for its start too, which counted as playing it.
    shown = page(cast, "rep", f"documents/{video.id}/reader/").content.decode()
    assert (
        f'preload="none" src="/b/{cast.A.id}/documents/{video.id}/view/"' in shown
        and 'preload="metadata"' not in shown
    )
    assert page(cast, "rep", f"documents/{video.id}/view/").status_code == 200
    assert row(cast, "admin", cast.A)["unopened"] == 0


def test_a_reports_video_counts_only_for_staff_who_may_read_its_report(cast):
    version = sent(cast.A, "SYNTHETIC Σεπτέμβριος")
    video_of(cast.A, version)
    send(
        cast,
        "admin",
        "SYNTHETIC για τη μισθοδοσία",
        document_id=str(version.document_id),
        required_right="payroll",
    )
    counted(cast.A)
    assert (row(cast, "admin", cast.A)["unopened"], row(cast, "clerk", cast.A)["unopened"]) == (2, 0)
    assert "Βίντεο" not in section(cast, "clerk", cast.A)


# UNOPENED-10: the client's people who left still opened it; the office's people never do, even after leaving ---------


def test_an_opening_by_someone_who_since_left_still_counts_and_the_offices_never_does(cast):
    by_client = sent(cast.A, "SYNTHETIC opened by the client")
    by_office = sent(cast.A, "SYNTHETIC opened by the office")
    assert page(cast, "rep", f"documents/{by_client.document_id}/view/").status_code == 200
    assert page(cast, "clerk", f"documents/{by_office.document_id}/view/").status_code == 200
    with tenant_context(cast.A.id):
        Membership.objects.filter(person__in=[cast.rep, cast.clerk]).update(active=False)
    counted(cast.A)
    assert row(cast, "admin", cast.A)["unopened"] == 1
    card = section(cast, "admin", cast.A)
    assert "SYNTHETIC opened by the office" in card and "SYNTHETIC opened by the client" not in card


# UNOPENED-11: only the first opening by the client's people counts the office's numbers again ----------------------


def test_only_the_first_opening_by_the_clients_people_counts_again(cast, monkeypatch):
    """Each count reads all of the client's numbers under its lock: a file opened already changes none of them."""
    version = sent(cast.A, "SYNTHETIC Σεπτέμβριος")
    other = sent(cast.A, "SYNTHETIC Αύγουστος")
    counted(cast.A)
    counts, real = [], digest.refresh
    monkeypatch.setattr(digest, "refresh", lambda *args, **kwargs: counts.append(1) or real(*args, **kwargs))
    assert page(cast, "admin", f"documents/{version.document_id}/view/").status_code == 200
    assert counts == []  # the office's own opening changes nothing
    assert page(cast, "rep", f"numbers/{version.id}/").status_code == 200
    assert counts == [1]
    for who, path in (
        ("rep", f"documents/{version.document_id}/view/"),
        ("owner_a", f"documents/{version.document_id}/download/"),
        ("rep", f"numbers/{version.id}/"),
    ):
        assert page(cast, who, path).status_code == 200, path
    assert counts == [1]  # opened already: the report's frame, a download, another person, the page again
    assert page(cast, "owner_a", f"documents/{other.document_id}/download/").status_code == 200
    assert counts == [1, 1] and row(cast, "admin", cast.A)["unopened"] == 0


# UNOPENED-12: a file leaving within 5 days makes its client need the office


def test_a_client_needs_the_office_once_a_file_nobody_opened_leaves_within_5_days(cast, monkeypatch):
    secret = key(cast, ["clients:read"])[1]
    give_payroll(cast)  # one of the files below is a payroll one
    agent = connector(secret)

    def attention():
        return {
            item["afm"]: item["attention"]
            for item in api(secret).get("/api/office/clients/").json()["clients"]
        }

    def marked(who):
        """{client: whether its row on the start page is one «Μόνο όσοι χρειάζονται κάτι» keeps}."""
        start = cast.client(who).get("/office/").content.decode()
        afms = {str(cast.A.id): AFM["A"], str(cast.B.id): AFM["B"]}
        return {
            afms[found]: flag == "1"
            for flag, found in re.findall(
                r'data-attention="(\d)"><td data-label="Πελάτης"><a href="/b/([0-9a-f-]+)/office/"', start
            )
        }

    sent(cast.A, "SYNTHETIC in 6 days", days_ago=FOLDER_DAYS - 6)
    counted(cast.A, cast.B)
    assert attention() == {AFM["A"]: False, AFM["B"]: False} and marked("admin") == {
        AFM["A"]: False,
        AFM["B"]: False,
    }
    assert api(secret).get(f"/api/office/clients/{AFM['A']}/").json()["attention"] is False
    assert '<span class="chip">Λήγει σε 6 ημέρες</span>' in section(cast, "admin", cast.A)
    sent(cast.A, "SYNTHETIC in 5 days", days_ago=FOLDER_DAYS - 5, right="payroll")
    counted(cast.A)
    assert attention() == {AFM["A"]: True, AFM["B"]: False} and marked("admin") == {
        AFM["A"]: True,
        AFM["B"]: False,
    }
    assert api(secret).get(f"/api/office/clients/{AFM['A']}/").json()["attention"] is True
    assert '<span class="chip act">Λήγει σε 5 ημέρες</span>' in section(cast, "admin", cast.A)
    listed, failed = call(agent, "list_clients", {"needs_attention": True})
    assert not failed and [item["afm"] for item in listed["clients"]] == [AFM["A"]]
    # Each member of staff by the files they may open: the clerk, without payroll, has only the one in 6 days.
    assert marked("clerk")[AFM["A"]] is False
    # The days are counted at each reading: a day later the file in 6 days needs the clerk too, before any sweep.
    at(monkeypatch, timezone.now() + timedelta(days=1))
    assert marked("clerk")[AFM["A"]] is True
