"""Journey 3: the client sends files from «Ο φάκελός σας» (a Greek name longer than the app keeps, and a CSV); the
first answer is lost on the way back and the person presses «Αποστολή» again; the files arrive once, are scanned by
the files worker, and both the client and the office see them."""

import pytest

from .conftest import SIZES, SUBMIT
from .content import pdf

LONG = (
    "Τιμολόγιο αγορών Οκτωβρίου 2026 από τον προμηθευτή καφέ και ζάχαρης «Συνθετική Εταιρεία Τροφίμων Αθηνών "
    "Α.Ε.» αριθμός 000123 μαζί με τα συνοδευτικά δελτία αποστολής για το λογιστήριο.pdf"
)
CSV = "Αποδείξεις ταμείου Οκτωβρίου.csv"


@pytest.mark.parametrize("size", SIZES)
def test_client_sends_files_and_office_sees_them(size, office, make_client, stack):
    assert len(LONG) > 160
    client = make_client(size)
    owner, desk = client.owner, office.admin
    owner.goto(f"{client.path}documents/?from=you", shot=f"j03-01-{size}-client-sent-files-empty")
    form = owner.page.locator(f"form[action='{client.path}documents/upload/']")
    form.locator("label.drop input[type=file]").set_input_files(
        [
            {
                "name": LONG,
                "mimeType": "application/pdf",
                "buffer": pdf("SYNTHETIC purchase invoice 2026-10"),
            },
            {"name": CSV, "mimeType": "text/csv", "buffer": "ημερομηνία,ποσό\n2026-10-05,12.40\n".encode()},
        ]
    )

    # The first answer is lost after the server took the files (a dropped connection on the way back).
    lost = []

    def lose_answer(route):
        if not lost:
            lost.append(route.fetch(timeout=30_000).status)
            route.abort("connectionreset")
        else:
            route.continue_()

    owner.page.route("**/documents/upload/", lose_answer)
    form.locator(SUBMIT).click()
    owner.page.wait_for_function(
        "() => !document.querySelector('form[data-once] button:not([type=button])').disabled"
    )
    assert lost == [201], lost
    owner.page.unroute("**/documents/upload/", lose_answer)
    owner.shoot(f"j03-02-{size}-client-answer-lost")
    status, body = owner.submit(form.locator(SUBMIT), "/documents/upload/")
    assert status == 201 and len(body["ids"]) == 2, body
    rows = stack.rows(
        f"SELECT id, name, scan_state FROM documents_document WHERE business_id = '{client.id}'"
    )
    assert len(rows) == 2, f"the retry made new files: {len(rows)} on the server"
    assert {r[0] for r in rows} == set(body["ids"]), (
        "the retry is answered with the files sent the first time"
    )

    stack.wait_jobs()  # the files worker scans them (the ClamAV stand-in)
    states = dict(
        (r[0], r[1])
        for r in stack.rows(
            f"SELECT name, scan_state FROM documents_document WHERE business_id = '{client.id}'"
        )
    )
    assert set(states.values()) == {"clean"}, states
    kept = next(name for name in states if name.endswith(".pdf"))
    assert len(kept) <= 160 and kept.startswith(LONG[:100]), "a long name is shortened before its extension"

    owner.goto(f"{client.path}documents/?from=you", shot=f"j03-03-{size}-client-sent-files")
    text = owner.body()
    assert LONG[:40] in text and CSV in text, text[:1500]

    desk.goto(f"/b/{client.id}/office/", shot=f"j03-04-{size}-office-client-page-files")
    office_page = desk.body()
    desk.goto(f"/b/{client.id}/office/inbox/", shot=f"j03-05-{size}-office-inbox-files")
    inbox = desk.body()
    assert "Αποστολή αρχείου" in office_page + inbox, "the office is told what the client sent"
    assert LONG[:40] in inbox and CSV in inbox, inbox[:2000]
