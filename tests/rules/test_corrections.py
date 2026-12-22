"""CORRECT-01..07: what a client and the office see when something already sent changes. A renamed correction, an old
report opened from an old link, a payment said paid, a document sent twice, a new member of staff and payroll, an
installation without AI, and the first report of a client with no figures. Synthetic data only."""

import pytest
from django.utils import timezone

from apps.accounts.invitation_mail import compose
from apps.ai_jobs.models import AIJob
from apps.approvals.models import Approval
from apps.businesses.models import FirmStaff, Membership, OfficeAlert
from apps.businesses.services import add_staff, give_every_client, provision_business
from apps.documents.models import Document
from apps.obligations.models import RequestLine
from apps.obligations.services import PAYMENT_TEXT
from apps.publishing.models import Submission, Version
from core.policy import RIGHTS
from core.tenancy import tenant_context
from tests.rules.test_folder import from_form
from tests.rules.test_numbers import html, office_act, paid_payment, post
from tests.rules.test_requests import ask, line_of, upload
from tests.support.content import pdf

NOTE = {"note": "SYNTHETIC το διάβασα ολόκληρο", "rendered_review": "true"}


@pytest.fixture(autouse=True)
def no_ai(settings):
    """As an installation runs out of the box: no model anywhere, a person reviews every report."""
    settings.AI_KINDS = frozenset()


def paper(cast, words):
    return pdf((f"AFM {cast.A.afm} period 2026-09 {words}",))


def sent(cast, jobs, words, title, expect=201, **fields):
    answer = from_form(cast, paper(cast, words), f"{cast.A.afm}_2026-09_{title}.pdf", title=title, **fields)
    assert answer.status_code == expect, answer.content
    jobs.run()
    return answer.json()


def published(cast, jobs, words, title, **fields):
    item = sent(cast, jobs, words, title, **fields)["id"]
    done = post(cast, "admin", f"office/publish/{item}/approve/", NOTE)
    assert done.status_code == 200, done.content
    with tenant_context(cast.A.id):
        return Submission.objects.select_related("version", "deliverable").get(id=item).version


def current(cast):
    with tenant_context(cast.A.id):
        return list(Version.objects.filter(status="published").values_list("title", flat=True))


# CORRECT-01: a correction under another name ----------------------------------------------------------------------
def test_a_renamed_correction_replaces_the_report_and_closes_its_approval(cast, jobs):
    first = published(cast, jobs, "SYNTHETIC 480", "SYNTHETIC υπόλοιπο")
    asked = post(
        cast,
        "admin",
        "approvals/create/",
        {
            "approver": cast.owner_a.pk,
            "kind": "internal",
            "title": "SYNTHETIC έγκριση 480",
            "document_id": str(first.document_id),
        },
    )
    assert asked.status_code == 201, asked.content
    with tenant_context(cast.A.id):
        waiting = Approval.objects.filter(document_id=first.document_id, decision="pending").get()
    second = published(cast, jobs, "SYNTHETIC 450", "SYNTHETIC διορθωμένη κατάσταση", replaces=str(first.id))
    assert (second.deliverable_id, second.number) == (first.deliverable_id, 2)
    assert current(cast) == ["SYNTHETIC διορθωμένη κατάσταση"]
    with tenant_context(cast.A.id):
        assert Version.objects.get(id=first.id).status == "superseded"
        assert Approval.objects.get(id=waiting.id).decision == "cancelled"
    late = post(cast, "owner_a", f"approvals/{waiting.id}/decide/", {"decision": "approved"})
    assert late.status_code >= 400
    with tenant_context(cast.A.id):
        assert Approval.objects.get(id=waiting.id).decision == "cancelled"


def test_a_second_report_of_the_period_says_whether_it_replaces_one(cast, jobs):
    first = published(cast, jobs, "SYNTHETIC 480", "SYNTHETIC υπόλοιπο")
    unsaid = sent(cast, jobs, "SYNTHETIC 450", "SYNTHETIC άλλο όνομα", expect=409)
    assert unsaid["error"] == "replacement_unclear" and "SYNTHETIC υπόλοιπο" in unsaid["message"]
    with tenant_context(cast.A.id):
        assert Submission.objects.count() == 1 and Document.objects.count() == 1  # nothing was kept of it
    page = html(cast, "admin", "office/publish/")
    assert 'name="replaces"' in page and f'value="{first.id}"' in page
    published(cast, jobs, "SYNTHETIC 77", "SYNTHETIC άλλη αναφορά", replaces="new")
    assert sorted(current(cast)) == ["SYNTHETIC άλλη αναφορά", "SYNTHETIC υπόλοιπο"]
    taken = sent(cast, jobs, "SYNTHETIC 78", "SYNTHETIC υπόλοιπο", expect=409, replaces="new")
    assert taken["error"] == "title_in_use"  # never the next version of a report it was told apart from
    # The same title needs no answer: it is the next version, as before.
    assert published(cast, jobs, "SYNTHETIC 481", "SYNTHETIC υπόλοιπο").number == 2


def test_a_correction_of_a_report_corrected_meanwhile_is_refused_and_a_retry_is_not(cast, jobs):
    first = published(cast, jobs, "SYNTHETIC 480", "SYNTHETIC υπόλοιπο")
    chosen = {"replaces": str(first.id)}
    published(cast, jobs, "SYNTHETIC 450", "SYNTHETIC διόρθωση", **chosen)
    stale = sent(cast, jobs, "SYNTHETIC 430", "SYNTHETIC παλιά σελίδα", expect=409, **chosen)
    assert stale["error"] == "replaced_report_changed"
    again = sent(
        cast, jobs, "SYNTHETIC 450", "SYNTHETIC διόρθωση", expect=200, **chosen
    )  # the answer was lost
    with tenant_context(cast.A.id):
        assert Submission.objects.count() == 2 and Submission.objects.filter(id=again["id"]).exists()
    assert current(cast) == ["SYNTHETIC διόρθωση"]


@pytest.mark.parametrize("fields", [{"period": "2026-08"}, {"category": "vat"}])
def test_a_correction_keeps_the_period_and_the_kind(cast, jobs, fields):
    first = published(cast, jobs, "SYNTHETIC 480", "SYNTHETIC υπόλοιπο")
    refused = sent(cast, jobs, "SYNTHETIC 450", "SYNTHETIC x", expect=409, replaces=str(first.id), **fields)
    assert refused["error"] == "replaced_report_mismatch"


def test_a_form_cannot_name_a_report_its_sender_may_not_read(cast, jobs):
    first = published(cast, jobs, "SYNTHETIC 480", "SYNTHETIC μισθοδοσία", category="payroll")
    with tenant_context(cast.A.id):
        clerk = Membership.objects.get(person=cast.people["clerk"])
        clerk.rights = sorted(RIGHTS - {"payroll"})
        clerk.save()
    answer = from_form(
        cast, paper(cast, "SYNTHETIC 1"), "x.pdf", who="clerk", title="SYNTHETIC x", replaces=str(first.id)
    )
    assert (answer.status_code, answer.json()["error"]) == (404, "replaced_report_not_found")
    assert "SYNTHETIC μισθοδοσία" not in html(cast, "clerk", "office/publish/")


def test_a_correction_sent_before_the_first_was_approved_replaces_it(cast, jobs):
    """Without AI every report waits for a person, so a correction often comes before the first one's «Δημοσίευση»."""
    first = sent(cast, jobs, "SYNTHETIC 480", "SYNTHETIC υπόλοιπο")["id"]
    unsaid = sent(cast, jobs, "SYNTHETIC 450", "SYNTHETIC διόρθωση", expect=409)
    assert unsaid["error"] == "replacement_unclear" and "SYNTHETIC υπόλοιπο" in unsaid["message"]
    pending = sent(cast, jobs, "SYNTHETIC 77", "SYNTHETIC υπόλοιπο", expect=409, replaces="new")
    assert (
        pending["error"] == "title_in_use"
    )  # the title waits already: it would have become its next version
    assert f'value="{first}"' in html(cast, "admin", "office/publish/")
    chosen = {"replaces": first}
    published(cast, jobs, "SYNTHETIC 450", "SYNTHETIC διόρθωση", **chosen)
    late = post(cast, "admin", f"office/publish/{first}/approve/", NOTE)
    assert late.status_code == 409 and current(cast) == ["SYNTHETIC διόρθωση"]
    assert f'value="{first}"' not in html(cast, "admin", "office/publish/")
    again = sent(cast, jobs, "SYNTHETIC 450", "SYNTHETIC διόρθωση", expect=200, **chosen)  # a lost answer
    with tenant_context(cast.A.id):
        assert Submission.objects.filter(id=again["id"]).exists() and Submission.objects.count() == 2
    stale = sent(cast, jobs, "SYNTHETIC 430", "SYNTHETIC x", expect=409, **chosen)
    assert stale["error"] == "replaced_report_changed"


def test_a_first_report_approved_before_its_waiting_correction_is_replaced_by_it(cast, jobs):
    first = sent(cast, jobs, "SYNTHETIC 480", "SYNTHETIC υπόλοιπο")["id"]
    second = sent(cast, jobs, "SYNTHETIC 450", "SYNTHETIC διόρθωση", replaces=first)["id"]
    for item in (first, second):
        assert post(cast, "admin", f"office/publish/{item}/approve/", NOTE).status_code == 200
    assert current(cast) == ["SYNTHETIC διόρθωση"]


@pytest.mark.parametrize("category", ["report", "bank"])
def test_the_title_a_correction_took_names_the_same_report(cast, jobs, category):
    kind = {"category": category}
    first = published(cast, jobs, "SYNTHETIC 480", "SYNTHETIC υπόλοιπο", **kind)
    published(cast, jobs, "SYNTHETIC 450", "SYNTHETIC διόρθωση", replaces=str(first.id), **kind)
    taken = sent(cast, jobs, "SYNTHETIC 1", "SYNTHETIC διόρθωση", expect=409, replaces="new", **kind)
    assert taken["error"] == "title_in_use"
    assert published(cast, jobs, "SYNTHETIC 440", "SYNTHETIC διόρθωση", **kind).number == 3
    assert current(cast) == ["SYNTHETIC διόρθωση"]


def test_staff_with_payroll_and_without_reports_are_asked_too(cast, jobs):
    first = published(cast, jobs, "SYNTHETIC 480", "SYNTHETIC μισθοδοσία", category="payroll")
    with tenant_context(cast.A.id):
        clerk = Membership.objects.get(person=cast.people["clerk"])
        clerk.rights = sorted(RIGHTS - {"reports"})
        clerk.save()
    raw, form = (
        paper(cast, "SYNTHETIC 450"),
        {"who": "clerk", "category": "payroll", "title": "SYNTHETIC νέα"},
    )
    unsaid = from_form(cast, raw, "x.pdf", **form)
    assert (unsaid.status_code, unsaid.json()["error"]) == (409, "replacement_unclear")
    assert f'value="{first.id}"' in html(cast, "clerk", "office/publish/")
    assert from_form(cast, raw, "x.pdf", replaces=str(first.id), **form).status_code == 201


def test_a_correction_of_a_report_with_a_long_reference_is_taken(cast, jobs, monkeypatch):
    from tests.support.content import Office

    office = Office(cast, jobs, monkeypatch, auto=False)
    first = office.send(paper(cast, "SYNTHETIC 480"), "report-2026-09.pdf", source_ref="api:" + "k" * 150)
    jobs.run()
    with tenant_context(cast.A.id):
        first = str(Submission.objects.get().id)
    assert post(cast, "admin", f"office/publish/{first}/approve/", NOTE).status_code == 200
    published(cast, jobs, "SYNTHETIC 450", "SYNTHETIC διόρθωση", replaces=first)
    assert current(cast) == ["SYNTHETIC διόρθωση"]


# CORRECT-02: the old report, opened from an old link ----------------------------------------------------------------
def test_an_old_report_says_so_before_anything_else_and_leads_to_the_current_one(cast, jobs):
    first = published(cast, jobs, "SYNTHETIC 480", "SYNTHETIC υπόλοιπο")
    old, reader = f"numbers/{first.id}/", f"documents/{first.document_id}/reader/"
    for path in (old, reader):
        assert "Παλαιότερη έκδοση" not in html(cast, "owner_a", path)
    second = published(cast, jobs, "SYNTHETIC 450", "SYNTHETIC διόρθωση", replaces=str(first.id))
    for path in (old, reader):
        page = html(cast, "owner_a", path)
        assert (
            f'href="/b/{cast.A.id}/numbers/{second.id}/"' in page.split("older-version")[1].split("</div>")[0]
        )
        assert page.index("Παλαιότερη έκδοση") < page.index(f"documents/{first.document_id}/download/")
    assert "Παλαιότερη έκδοση" not in html(cast, "owner_a", f"numbers/{second.id}/")
    gone = post(cast, "admin", f"office/versions/{second.id}/withdraw/", {"note": "SYNTHETIC λάθος"})
    assert gone.status_code == 200, gone.content
    for path in (old, reader):
        page = html(cast, "owner_a", path)
        assert "Δεν υπάρχει τώρα έκδοση που να ισχύει" in page and f"numbers/{second.id}/" not in page


def test_an_old_payslip_never_says_that_none_holds_when_one_does(cast, jobs):
    first = published(cast, jobs, "SYNTHETIC 480", "SYNTHETIC μισθοδοσία", category="payroll")
    second = published(cast, jobs, "SYNTHETIC 450", "SYNTHETIC μισθοδοσία", category="payroll")
    old = f"documents/{first.document_id}/reader/"
    assert f"numbers/{second.id}/" in html(cast, "owner_a", old)
    with tenant_context(cast.A.id):
        owner = Membership.objects.get(person=cast.owner_a)
        owner.rights = sorted(RIGHTS - {"reports"})
        owner.save()
    page = html(cast, "owner_a", old)
    assert "Παλαιότερη έκδοση" in page and "Αντικαταστάθηκε από νεότερη έκδοση" in page
    assert "Δεν υπάρχει τώρα έκδοση" not in page and f"numbers/{second.id}/" not in page


# CORRECT-03: a payment said paid ------------------------------------------------------------------------------------
def test_no_page_or_file_asks_again_for_a_payment_said_paid(cast):
    item, _said = paid_payment(cast)
    detail = f"obligations/{item}/"

    def client():
        file = cast.client("owner_a").get(cast.page(cast.A, "calendar.ics")).content.decode()
        page = html(cast, "owner_a", detail)
        return {
            "pay": any(w in page for w in ("data-copy-value", ">Πλήρωσα<", "Πώς πληρώνετε", PAYMENT_TEXT)),
            "home": "data-copy-value" in html(cast, "owner_a", ""),
            "file": "Πληρώστε το ποσό" in file.replace("\r\n ", ""),
            "still": "εκκρεμεί ακόμη" in page or "εκκρεμεί ακόμη" in file.replace("\r\n ", ""),
        }

    nothing = {"pay": False, "home": False, "file": False, "still": False}
    assert client() == nothing
    page = html(cast, "owner_a", detail)
    assert "Καταγράψαμε ότι δηλώσατε την πληρωμή" in page and "Δεν χρειάζεται να πληρώσετε ξανά" in page
    file = cast.client("owner_a").get(cast.page(cast.A, "calendar.ics")).content.decode().replace("\r\n ", "")
    assert "Δηλώσατε ότι πληρώσατε" in file
    assert "data-copy-value" in html(cast, "admin", detail)  # the office still sees what it asked for
    assert office_act(cast, item, "reopen", 1).status_code == 200  # not paid after all: now it is asked again
    assert client()["pay"] and client()["file"] and client()["still"]
    assert post(cast, "owner_a", f"{detail}action/", {"action": "submit", "revision": 2}).status_code == 200
    assert client() == nothing
    assert "εκκρεμεί ακόμη" in html(cast, "admin", detail)  # the office reads all it wrote
    assert office_act(cast, item, "proof", 2, note="SYNTHETIC στείλτε το").status_code == 200
    assert client() == nothing and "SYNTHETIC στείλτε το" in html(cast, "owner_a", detail)
    assert office_act(cast, item, "complete", 3).status_code == 200
    assert client() == nothing


# CORRECT-04: a document sent twice ----------------------------------------------------------------------------------
def test_a_file_already_there_is_never_announced_as_sent(cast, jobs):
    made = ask(cast)
    bank, _invoices = made["lines"]
    one = pdf(("SYNTHETIC one",))
    first = upload(cast, "owner_a", bank, "one.pdf", raw=one)
    assert (first.status_code, first.json()["added"]) == (201, 1)
    again = upload(cast, "owner_a", bank, "one.pdf", raw=one)
    assert (again.status_code, again.json()["added"]) == (200, 0)
    assert "ήδη" in again.json()["message"] and len(line_of(cast, bank).document_ids) == 1
    both = upload(cast, "owner_a", bank, "one.pdf", raw=one, more=("two.pdf",))
    assert (both.status_code, both.json()["added"], both.json()["already_there"]) == (201, 1, 1)
    assert "Στάλθηκαν 2" not in both.json()["message"]


def test_a_file_of_an_earlier_round_does_not_answer_a_line_said_missing(cast, jobs):
    made = ask(cast)
    bank, _invoices = made["lines"]
    one = pdf(("SYNTHETIC one",))
    assert upload(cast, "owner_a", bank, "one.pdf", raw=one).status_code == 201
    jobs.run("scan_document")
    from tests.rules.test_requests import post as act

    assert act(cast, "admin", f"office/requests/{bank}/", {"action": "close"}).status_code == 200
    assert act(cast, "admin", f"office/requests/{bank}/", {"action": "reopen"}).status_code == 200
    assert act(cast, "owner_a", f"requests/{bank}/missing/", {}).status_code == 200
    same = upload(cast, "owner_a", bank, "one.pdf", raw=one)
    assert (same.status_code, same.json()["error"]) == (409, "files_already_sent")
    with tenant_context(cast.A.id):
        line = RequestLine.objects.get(id=bank)
    assert (line.status, line.document_ids) == ("missing", [])


def test_a_retry_with_an_old_file_and_a_new_one_is_the_answer_already_given(cast, jobs):
    made = ask(cast)
    bank, _invoices = made["lines"]
    one = pdf(("SYNTHETIC one",))
    assert upload(cast, "owner_a", bank, "one.pdf", raw=one).status_code == 201
    jobs.run("scan_document")
    from tests.rules.test_requests import post as act

    assert act(cast, "admin", f"office/requests/{bank}/", {"action": "close"}).status_code == 200
    assert act(cast, "admin", f"office/requests/{bank}/", {"action": "reopen"}).status_code == 200
    answers = [upload(cast, "owner_a", bank, "one.pdf", raw=one, more=("two.pdf",)) for _ in range(2)]
    assert [(a.status_code, a.json()["added"]) for a in answers] == [(201, 1), (200, 0)]
    assert len(line_of(cast, bank).document_ids) == 1


# CORRECT-05: payroll is opt-in for staff ----------------------------------------------------------------------------
@pytest.mark.parametrize("payroll", [False, True])
def test_a_new_member_of_staff_sees_payroll_only_when_given(cast, payroll):
    device = cast.devices["admin"]
    staff = add_staff(cast.admin, "synthetic-new@example.test", "staff", device=device)
    give_every_client(cast.admin, staff.id, device=device, payroll=payroll)
    with tenant_context(cast.A.id):
        rights = set(Membership.objects.get(person_id=staff.person_id).rights)
    assert rights == (RIGHTS if payroll else RIGHTS - {"payroll"})


def test_a_new_client_gives_payroll_to_administrators_alone(cast):
    new, _invitation, _token = provision_business(
        cast.admin, cast.devices["admin"], "SYNTHETIC νέος", "094000090", "synthetic-owner@example.test"
    )
    team = {s.person_id: s.role for s in FirmStaff.objects.filter(firm=cast.A.firm, active=True)}
    with tenant_context(new.id):
        roles = {m.person_id: set(m.rights) for m in Membership.objects.filter(person_id__in=team)}
    assert roles and all(("payroll" in roles[p]) == (team[p] == "admin") for p in roles)
    assert "staff" in team.values()


def test_giving_a_client_back_leaves_payroll_to_be_chosen(cast):
    import re

    def ticked():
        page = html(cast, "admin", "office/access/")
        (form,) = [
            form
            for form in re.findall(r"<details class=\"person-access\">.*?</details>", page, re.S)
            if cast.people["clerk"].email in form
        ]
        return {right for right, on in re.findall(r'name="rights" value="(\w+)"( checked)?', form) if on}

    with tenant_context(cast.A.id):
        Membership.objects.filter(person=cast.people["clerk"]).update(rights=sorted(RIGHTS))
    assert ticked() == RIGHTS  # what was given stays ticked
    with tenant_context(cast.A.id):
        Membership.objects.filter(person=cast.people["clerk"]).update(active=False)
    assert ticked() == RIGHTS - {"payroll"}


# CORRECT-06: an installation without AI -----------------------------------------------------------------------------
def test_without_ai_a_person_reviews_every_report_and_nothing_is_queued(cast, jobs):
    item = sent(cast, jobs, "SYNTHETIC 480", "SYNTHETIC υπόλοιπο")["id"]
    with tenant_context(cast.A.id):
        kept = Submission.objects.select_related("document").get(id=item)
        assert (kept.status, kept.ai_checks) == ("ready", {"skipped": "ai_off"})
        assert "ai_off_review" in kept.review_required and not AIJob.objects.exists()
        assert OfficeAlert.objects.filter(kind="publication_review", subject_id=kept.id).exists()
    page = html(cast, "admin", f"office/publish/{item}/")
    assert "Δεν χρησιμοποιείται AI" in page and "δεν γίνεται έλεγχος AI" in page
    unread = post(cast, "admin", f"office/publish/{item}/approve/", {"note": "SYNTHETIC"})
    assert (unread.status_code, unread.json()["error"]) == (409, "rendered_review_required")
    assert post(cast, "admin", f"office/publish/{item}/approve/", NOTE).status_code == 200


def test_without_ai_an_automation_never_publishes(cast, jobs, monkeypatch):
    from tests.support.content import Office

    office = Office(cast, jobs, monkeypatch, auto=True)
    item = office.send(f"AFM {cast.A.afm} period 2026-09 SYNTHETIC".encode())
    jobs.run()
    kept = office.submission(item)
    assert (kept.status, kept.version_id) == ("ready", None)


# CORRECT-07: the first report, and a lost PIN ----------------------------------------------------------------------
def test_the_first_report_shows_on_the_first_page_without_any_figures(cast, jobs):
    first = published(cast, jobs, "SYNTHETIC 480", "SYNTHETIC υπόλοιπο")
    page = html(cast, "owner_a", "")
    assert "Τα έσοδα, τα έξοδα και ο ΦΠΑ κάθε περιόδου θα εμφανίζονται εδώ" in page
    box = page.split("latest-report")[1].split("</section>")[0]
    assert "SYNTHETIC υπόλοιπο" in box and f"numbers/{first.id}/" in box
    assert timezone.localtime(first.published_at).strftime("%d/%m/%Y") in box


def test_the_invitation_tells_someone_locked_out_to_call_the_office(cast):
    _new, invitation, _token = provision_business(
        cast.admin, cast.devices["admin"], "SYNTHETIC νέος", "094000090", "synthetic-owner@example.test"
    )
    _subject, words = compose(invitation, "https://one.example.test/x", cast.A, "SYNTHETIC γραφείο")
    locked_out = next(line for line in words.splitlines() if line.startswith("Αν ξεχάσετε το PIN"))
    assert "καλέστε το γραφείο στον αριθμό που ήδη γνωρίζετε" in locked_out and "εφαρμογή" not in locked_out


# CORRECT-08: AI switched off, and the office's own tools ------------------------------------------------------------
@pytest.mark.parametrize("by", ["sweep", "retry"])
def test_reports_that_waited_for_the_ai_check_go_to_a_person_once_it_is_off(cast, jobs, settings, by):
    from apps.publishing.services import release_unchecked, requeue_check

    settings.AI_KINDS = frozenset({"publication_check"})
    item = sent(cast, jobs, "SYNTHETIC 480", "SYNTHETIC υπόλοιπο")["id"]
    with tenant_context(cast.A.id):
        assert Submission.objects.get(id=item).status == "awaiting_ai" and release_unchecked() == 0
    settings.AI_KINDS = frozenset()
    with tenant_context(cast.A.id):
        if by == "sweep":
            assert (release_unchecked(), release_unchecked()) == (1, 0)
        else:
            requeue_check(Submission.objects.get(id=item))
        kept = Submission.objects.get(id=item)
        assert (kept.status, kept.ai_checks) == ("ready", {"skipped": "ai_off"})
        assert OfficeAlert.objects.filter(kind="publication_review", subject_id=kept.id).exists()
    assert post(cast, "admin", f"office/publish/{item}/approve/", NOTE).status_code == 200


def test_the_connector_says_that_a_person_must_publish_when_no_ai_checks():
    from tools.office_mcp import _mydata_visibility

    assert _mydata_visibility("accepted", "received") == "after_checks"
    assert _mydata_visibility("accepted", "received", person=True) == "awaiting_office_review"
    assert _mydata_visibility("accepted", "published", person=True) == "now"
