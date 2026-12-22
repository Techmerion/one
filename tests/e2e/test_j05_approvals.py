"""Journey 5: the office asks the owner to approve a prepared (published) file; the owner approves one request and
rejects another with a comment; the office sees each decision; every message shown is the one the code sends."""

import pytest

from .conftest import SIZES
from .flows import SUBMIT, publish_report

ASKED = "Ελέγξτε το αίτημα και επιλέξτε έγκριση ή απόρριψη."  # core/views.py approval_create, notify
DECIDED = "Η απόφασή σας καταγράφηκε. Το γραφείο ενημερώθηκε."  # core/views.py approval_decide
OFFICE_TOLD = "Δείτε την απάντηση σε αίτημα έγκρισης."  # apps/approvals/services.py decide, notify_office


def ask(desk, client, title, document=None):
    desk.goto(f"/b/{client.id}/office/approvals/")
    form = desk.page.locator(f"form[action='/b/{client.id}/approvals/create/']")
    if not form.is_visible():
        desk.page.locator("#approvals details > summary").first.click()
    form.locator("[name=title]").fill(title)
    approver = form.locator("[name=approver] option", has_text=client.owner_email).get_attribute("value")
    form.locator("[name=approver]").select_option(approver)
    form.locator("[name=description]").fill("Συνθετικό: ελέγξτε τα ποσά πριν την υποβολή.")
    if document:
        form.locator("[name=document_id]").select_option(document)
    status, body = desk.submit(form.locator(SUBMIT), "/approvals/create/")
    assert status == 201, body
    assert body["message"] == f"Το αίτημα στάλθηκε για έγκριση ({client.owner_email}).", body["message"]
    desk.page.wait_for_load_state("networkidle")
    return body["id"]


def decide(owner, client, approval, button, comment):
    owner.goto(f"{client.path}business/#approval-{approval}")
    item = owner.page.locator(f"form[action='{client.path}approvals/{approval}/decide/']")
    item.locator("[name=comment]").fill(comment)
    status, body = owner.submit(item.locator(f"button[value={button}]"), f"/approvals/{approval}/decide/")
    assert status in (200, 201) and body["decision"] == button, body
    assert body["message"] == DECIDED, body["message"]
    return body


@pytest.mark.parametrize("size", SIZES)
def test_owner_approves_and_rejects_office_requests(size, office, make_client, stack):
    client = make_client(size)
    desk, owner = office.admin, client.owner
    _version, document = publish_report(stack, desk, client, "Δήλωση ΦΠΑ Σεπτεμβρίου 2026 (προσχέδιο)")

    first = ask(desk, client, "Δήλωση ΦΠΑ Σεπτεμβρίου 2026", document)
    desk.goto(f"/b/{client.id}/office/approvals/", shot=f"j05-01-{size}-office-approval-asked")
    second = ask(desk, client, "Πληρωμή εισφορών ΕΦΚΑ Σεπτεμβρίου")
    stack.wait_jobs()

    owner.goto(f"{client.path}notifications/", shot=f"j05-02-{size}-client-notified")
    assert ASKED in owner.body()
    owner.goto(f"{client.path}business/", shot=f"j05-03-{size}-client-approvals-waiting")
    assert "Δήλωση ΦΠΑ Σεπτεμβρίου 2026" in owner.body()

    decide(owner, client, first, "approved", "Εντάξει, προχωρήστε.")
    decide(owner, client, second, "rejected", "Το ποσό δεν συμφωνεί με το εκκαθαριστικό.")
    owner.shoot(f"j05-04-{size}-client-after-decisions")
    assert DECIDED in owner.feedback() or DECIDED in owner.body()
    stack.wait_jobs()

    desk.goto(f"/b/{client.id}/office/approvals/", shot=f"j05-05-{size}-office-sees-decisions")
    section = desk.page.locator("#approvals").inner_text()
    assert "Εγκρίθηκε" in section and "Απορρίφθηκε" in section, section
    # The client's reason for the rejection: not on the office's client page (observation reported), but readable
    # by the office on the client's «Επιχείρηση» page.
    desk.goto(f"/b/{client.id}/business/", shot=f"j05-05b-{size}-office-reads-client-business-page")
    assert "Το ποσό δεν συμφωνεί με το εκκαθαριστικό." in desk.body()
    desk.goto(f"/b/{client.id}/notifications/", shot=f"j05-06-{size}-office-notified")
    assert OFFICE_TOLD in desk.body()
