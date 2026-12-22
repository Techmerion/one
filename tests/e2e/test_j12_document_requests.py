"""Journey 12 (FEATURES_2026-10-20.md, 1): the office asks a client for two documents from the client's
page; the owner is told once, sends a file for one line from the first page and answers «Δεν υπάρχει» for the other;
the office is told of the answer, sees each line's state and closes one."""

import hashlib
from datetime import date

import pytest

from .conftest import SIZES
from .content import pdf
from .flows import SUBMIT

BANK = "Κίνηση λογαριασμού Eurobank, Σεπτέμβριος 2026"
INVOICES = "Τιμολόγια αγορών Σεπτεμβρίου 2026"
ASKED = (
    "Το αίτημα στάλθηκε και ο πελάτης ειδοποιήθηκε."  # core/views.py request_create, someone there to tell
)
TOLD = "Το γραφείο χρειάζεται κάποια έγγραφα από εσάς. Δείτε ποια στον χώρο σας."  # document_requests.REQUEST_NOTICE
ANSWERED = "απάντησε στο αίτημα εγγράφων"  # document_requests.ANSWERED_NOTICE
CLOSED = "Το έγγραφο έκλεισε."  # core/views.py request_line_act


@pytest.mark.parametrize("size", SIZES)
def test_the_office_asks_for_documents_and_the_client_answers_each_line(size, office, make_client, stack):
    client = make_client(size)
    desk, owner = office.admin, client.owner

    desk.goto(f"/b/{client.id}/office/asked/")
    desk.page.locator("#new-request > summary").click()
    form = desk.page.locator(f"form[action='/b/{client.id}/office/requests/']")
    form.locator("[name=lines]").fill(f"{BANK}\n{INVOICES}")
    desk.shoot(f"j12-01-{size}-office-asks")
    status, body = desk.submit(form.locator(SUBMIT), "/office/requests/")
    assert status == 201 and body["message"] == ASKED and len(body["lines"]) == 2, body
    bank_line, invoices_line = body["lines"]
    stack.wait_jobs()

    owner.goto(f"{client.path}notifications/", shot=f"j12-02-{size}-client-told")
    assert owner.body().count(TOLD) == 1
    owner.goto(client.path, shot=f"j12-03-{size}-client-first-page-lists-them")
    page = owner.body()
    # Without a date they stand on today. The list under the calendar names them in the client's words, and a
    # pressed line opens that day with each line's own form.
    assert "Έγγραφο που σας ζητήσαμε" in page and BANK in page and INVOICES in page
    owner.page.locator(".pending-list a", has_text=BANK).click()
    owner.page.locator("[data-day-panel]:not([hidden])").wait_for(state="visible")
    assert "Έγγραφο που ζήτησε το γραφείο" in owner.body()

    send = owner.page.locator(f"form[action='{client.path}requests/{bank_line}/files/']")
    raw = pdf(f"AFM {client.afm} SYNTHETIC bank statement")
    send.locator("input[type=file]").set_input_files(
        files=[{"name": "eurobank-2026-09.pdf", "mimeType": "application/pdf", "buffer": raw}]
    )
    status, answer = owner.submit(send.locator(SUBMIT), f"/requests/{bank_line}/files/")
    assert status in (200, 201), answer
    missing = owner.page.locator(f"form[action='{client.path}requests/{invoices_line}/missing/']")
    if not missing.is_visible():
        owner.goto(client.path)
        owner.page.locator(".pending-list a", has_text=INVOICES).click()
        owner.page.locator("[data-day-panel]:not([hidden])").wait_for(state="visible")
        missing = owner.page.locator(f"form[action='{client.path}requests/{invoices_line}/missing/']")
    missing.locator("xpath=ancestor::details[1]/summary").click()  # «Δεν υπάρχει» opens its note
    missing.locator("[name=note]").fill("Συνθετικό: δεν υπήρξαν αγορές τον Σεπτέμβριο.")
    status, answer = owner.submit(missing.locator(SUBMIT), f"/requests/{invoices_line}/missing/")
    assert status in (200, 201), answer
    owner.page.wait_for_url(
        lambda url: "#calendar" in url or url.rstrip("/").endswith(client.id), timeout=20_000
    )
    owner.page.wait_for_load_state("networkidle")  # the page comes back to the calendar, on the request's day
    owner.shoot(f"j12-04-{size}-client-answered")
    stack.wait_jobs()

    # Each line holds its own answer: the file on the bank line, «Δεν υπάρχει» on the other.
    lines = dict(
        row.split("\t", 1)
        for row in stack.psql(
            f"SELECT id, status || ':' || jsonb_array_length(document_ids) FROM obligations_requestline "
            f"WHERE id IN ('{bank_line}', '{invoices_line}')"
        ).splitlines()
    )
    assert lines == {bank_line: "sent:1", invoices_line: "missing:0"}, lines
    desk.goto(f"/b/{client.id}/notifications/", shot=f"j12-05-{size}-office-told-of-the-answer")
    assert desk.body().count(ANSWERED) == 1 and client.name in desk.body()  # two answers, one notice
    desk.goto(f"/b/{client.id}/office/asked/", shot=f"j12-06-{size}-office-sees-each-line")
    section = desk.page.locator("#requests").inner_text()
    assert BANK in section and INVOICES in section and "Δεν υπάρχει" in section, section
    # The bank line's file is the one the owner sent, in its row, and opens for the office.
    document, digest, scan = stack.psql(
        f"SELECT d.id, d.sha256, d.scan_state FROM obligations_requestline l JOIN documents_document d "
        f"ON d.id::text = l.document_ids->>0 WHERE l.id = '{bank_line}'"
    ).split("\t")
    assert (digest, scan) == (hashlib.sha256(raw).hexdigest(), "clean"), (digest, scan)
    row = desk.page.locator(f"#request-{bank_line}")
    assert row.locator(f"a[href='/b/{client.id}/documents/{document}/reader/']").count() == 1, (
        row.inner_html()
    )
    status, _file = desk.fetch(f"/b/{client.id}/documents/{document}/download/", method="GET")
    assert status == 200
    close = desk.page.locator(f"form[action='/b/{client.id}/office/requests/{invoices_line}/']")
    status, answer = desk.submit(close.locator("button[value=close]"), f"/office/requests/{invoices_line}/")
    assert status == 200 and answer["status"] == "closed" and answer["message"] == CLOSED, answer
    desk.goto(f"/b/{client.id}/office/asked/", shot=f"j12-07-{size}-office-closed-one")
    assert stack.psql(f"SELECT status FROM obligations_requestline WHERE id = '{invoices_line}'") == "closed"


STALE = (
    "Αυτό το έγγραφο άλλαξε στο μεταξύ. Ανανεώστε τη σελίδα για να δείτε τι ισχύει τώρα."  # _same_revision
)
DROPPED = "Το έγγραφο έκλεισε: το γραφείο δεν το χρειάζεται πια."  # core/views.py request_line_act


def test_a_close_from_a_page_older_than_the_clients_answer_asks_for_the_page_again(
    office, make_client, stack
):
    """The office's page showed one file, the client sent a second, and «Κλείσιμο» from
    that page took both as received. With the office's page left open, as it happened. Then the two closes (second
    review): a line nobody answered is not offered «Κλείσιμο», and «Δεν χρειάζεται πια» receives nothing."""
    client = make_client("desktop")
    desk, owner = office.admin, client.owner
    desk.goto(f"/b/{client.id}/office/asked/")
    desk.page.locator("#new-request > summary").click()
    form = desk.page.locator(f"form[action='/b/{client.id}/office/requests/']")
    form.locator("[name=lines]").fill(f"{BANK}\n{INVOICES}")
    status, body = desk.submit(form.locator(SUBMIT), "/office/requests/")
    assert status == 201 and len(body["lines"]) == 2, body
    line, other = body["lines"]
    stack.wait_jobs()
    today = date.today().isoformat()  # a request without a date stands on today

    def send(name, words):
        owner.goto(f"{client.path}?day={today}")
        owner.page.locator(f"[data-day-panel='{today}']").wait_for(state="visible")
        files = owner.page.locator(f"form[action='{client.path}requests/{line}/files/']")
        files.locator("input[type=file]").set_input_files(
            files=[{"name": name, "mimeType": "application/pdf", "buffer": pdf(f"AFM {client.afm} {words}")}]
        )
        status, answer = owner.submit(files.locator(SUBMIT), f"/requests/{line}/files/")
        assert status in (200, 201), answer
        stack.wait_jobs()

    def held():
        return stack.rows(
            "SELECT l.status, jsonb_array_length(l.document_ids)::text, (SELECT count(*) FROM documents_document d "
            "WHERE d.office_accepted AND l.document_ids ? d.id::text)::text "
            f"FROM obligations_requestline l WHERE l.id = '{line}'"
        )[0]

    send("first.pdf", "SYNTHETIC first statement")
    desk.goto(f"/b/{client.id}/office/asked/")  # the page the office leaves open: one file on the line
    row = desk.page.locator(f"#request-{line}")
    assert "first.pdf" in row.inner_text() and "second.pdf" not in row.inner_text()
    send("second.pdf", "SYNTHETIC second statement")
    assert held() == ["sent", "2", "0"]

    close = desk.page.locator(f"form[action='/b/{client.id}/office/requests/{line}/']")
    status, answer = desk.submit(
        close.locator("button[value=close]"), f"/office/requests/{line}/", expect_ok=False
    )
    assert status == 409 and answer["error"] == "request_changed" and answer["message"] == STALE, answer
    assert STALE in desk.feedback()
    desk.shoot("j12-08-office-close-from-an-older-page-refused")
    assert held() == ["sent", "2", "0"]  # nothing closed, no file taken as received

    desk.goto(f"/b/{client.id}/office/asked/", shot="j12-09-office-page-again-shows-both-files")
    row = desk.page.locator(f"#request-{line}")
    assert "first.pdf" in row.inner_text() and "second.pdf" in row.inner_text()
    close = desk.page.locator(f"form[action='/b/{client.id}/office/requests/{line}/']")
    status, answer = desk.submit(close.locator("button[value=close]"), f"/office/requests/{line}/")
    assert status == 200 and answer["status"] == "closed" and answer["closed_as"] == "received", answer
    assert held() == ["closed", "2", "2"]

    # The line nobody answered: «Κλείσιμο» is not offered, and «Δεν χρειάζεται πια» closes it and receives nothing.
    desk.goto(f"/b/{client.id}/office/asked/")
    drop = desk.page.locator(f"form[action='/b/{client.id}/office/requests/{other}/']")
    assert (
        drop.locator("button[value=close]").count() == 0 and drop.locator("button[value=drop]").count() == 1
    )
    status, answer = desk.submit(drop.locator("button[value=drop]"), f"/office/requests/{other}/")
    assert status == 200 and answer["closed_as"] == "dropped" and answer["message"] == DROPPED, answer
    desk.goto(f"/b/{client.id}/office/asked/", shot="j12-10-office-dropped-a-line-it-needs-no-longer")
    assert "Δεν χρειάζεται πια" in desk.page.locator(f"#request-{other}").inner_text()
    assert stack.psql(f"SELECT closed_as FROM obligations_requestline WHERE id = '{other}'") == "dropped"
    owner.goto(f"{client.path}?day={today}")
    assert INVOICES not in owner.body()  # it left the client's page, as any closed line does
