"""Journey 4: the office publishes a report (file and summary) to the client's folder and the same file to the bank
folder; the files worker scans them, the AI worker checks them, a person presses «Δημοσίευση»; the owner is told,
opens and downloads it and reads «Διαθέσιμο έως»; 31 days later the sweep removes them and the pages answer 410,
saying the office keeps a copy."""

import hashlib
import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from .conftest import SIZES, SUBMIT
from .content import pdf
from .flows import approve_publication, wait_ready

SUMMARY = "Συνθετική περίληψη: τα έσοδα του Σεπτεμβρίου ανέβηκαν 6% σε σχέση με τον Αύγουστο."
NOTICE = "Νέο αρχείο από το γραφείο στον χώρο σας. Κατεβάστε το μέσα σε 30 ημέρες."
GONE = "Αντίγραφο κρατά το γραφείο"


@pytest.mark.parametrize("size", SIZES)
def test_report_published_told_downloaded_and_gone_after_30_days(size, office, make_client, stack):
    client = make_client(size)
    desk, owner = office.admin, client.owner
    raw = pdf(
        f"AFM {client.afm} period 2026-09 SYNTHETIC trial balance",
        "SYNTHETIC page two",
        "SYNTHETIC page three",
    )
    name = f"{client.afm}_2026-09_Ισοζύγιο.pdf"

    # The client's folder: as the office's scripts send it, with a summary.
    desk.goto(f"/b/{client.id}/office/publish/", shot=f"j04-01-{size}-office-publish-empty")
    metadata = {
        "title": "Ισοζύγιο Σεπτεμβρίου 2026",
        "afm": client.afm,
        "period": "2026-09",
        "source_ref": "e2e-trial-balance-2026-09",
        "sha256": hashlib.sha256(raw).hexdigest(),
        "idempotency_key": f"e2e-{client.id}-tb-2026-09",
        "summary": SUMMARY,
    }
    folder_sub = desk.post(
        f"/b/{client.id}/office/publish/upload/",
        {"metadata": json.dumps(metadata, ensure_ascii=False)},
        {"file": (name, "application/pdf", raw)},
    )["id"]
    # The bank folder: the same file through the «Νέα αναφορά» form.
    desk.goto(f"/b/{client.id}/office/publish/")
    form = desk.page.locator(f"form[action='/b/{client.id}/office/publish/upload/']")
    # A name without the AFM shows an example for the selected period, even after a manual change.
    period = form.locator("[name=period]")
    usual = period.input_value()
    options = period.locator("optgroup").first.locator("option")
    other = next(v for v in options.evaluate_all("os => os.map(o => o.value)") if v != usual)
    title = form.locator("[name=title]")
    hint = form.locator("[data-name-hint]")
    form.locator("input[type=file]").set_input_files(
        {"name": f"03-report-{other}.pdf", "mimeType": "application/pdf", "buffer": raw}
    )
    assert period.input_value() == other
    assert title.input_value() == "03-report"
    assert f"{client.afm}_{other}_" in hint.inner_text()
    period.select_option(usual)
    assert f"{client.afm}_{usual}_" in hint.inner_text()
    title.fill("Ισοζύγιο Σεπτεμβρίου 2026 για την τράπεζα")
    form.locator("input[type=file]").set_input_files(
        {"name": name, "mimeType": "application/pdf", "buffer": raw}
    )
    assert title.input_value() == "Ισοζύγιο Σεπτεμβρίου 2026 για την τράπεζα"
    form.locator("[name=period]").select_option("2026-09")
    form.locator("[name=category]").select_option("bank")
    status, body = desk.submit(form.locator(SUBMIT), "/office/publish/upload/")
    assert status == 201, body
    bank_sub = body["id"]

    states = {s: wait_ready(stack, s) for s in (folder_sub, bank_sub)}
    desk.goto(f"/b/{client.id}/office/publish/", shot=f"j04-02-{size}-office-publish-checked")
    assert set(states.values()) == {"ready"}, states
    versions = [
        approve_publication(desk, client, folder_sub, f"j04-03-{size}-office-submission"),
        approve_publication(desk, client, bank_sub, None),
    ]
    stack.wait_jobs()

    # The owner is told, in the app (and by email when that channel is on).
    owner.goto(f"{client.path}notifications/", shot=f"j04-04-{size}-client-notifications")
    assert NOTICE in owner.body() or "Νέο αρχείο" in owner.body(), owner.body()[:1500]

    owner.goto(f"{client.path}documents/", shot=f"j04-05-{size}-client-folder-with-report")
    row = owner.page.locator("article.file-row", has_text="Ισοζύγιο Σεπτεμβρίου 2026").first
    published = stack.psql(
        "SELECT d.relay_from FROM documents_document d JOIN publishing_submission s ON s.document_id = d.id "
        f"WHERE s.id = '{folder_sub}'"
    )
    expires = datetime.fromisoformat(published) + timedelta(days=30)
    until = expires.astimezone(ZoneInfo("Europe/Athens")).strftime("%d/%m/%Y")
    assert f"Διαθέσιμο έως {until}" in row.inner_text(), row.inner_text()
    with owner.page.expect_download() as download:
        row.get_by_role("link", name="Λήψη").click()
    assert open(download.value.path(), "rb").read() == raw, "the client downloads the office's exact file"
    row.get_by_role("link", name="Άνοιγμα").first.click()
    owner.page.wait_for_load_state("networkidle")
    owner.shoot(f"j04-06-{size}-client-report-reader")
    reader_url = owner.page.url
    # Two quick presses show the page asked for last: its picture, its number and its text together.
    number, words = owner.page.locator("#pdf-page"), owner.page.locator("#pdf-text")
    picture = "document.querySelector('#pdf-canvas').toDataURL()"
    owner.page.locator("#pdf-page", has_text="1 / 3").wait_for()
    owner.page.evaluate("const next = document.querySelector('#pdf-next'); next.click(); next.click();")
    owner.page.locator("#pdf-page", has_text="3 / 3").wait_for()
    third = owner.page.evaluate(picture)
    assert "page three" in words.text_content()
    owner.page.evaluate(
        "document.querySelector('#pdf-prev').click(); document.querySelector('#pdf-next').click();"
    )
    owner.page.wait_for_timeout(1500)
    assert number.text_content() == "3 / 3" and "page three" in words.text_content()
    assert owner.page.evaluate(picture) == third
    owner.page.locator("#pdf-prev").click()
    owner.page.locator("#pdf-page", has_text="2 / 3").wait_for()
    assert "page two" in words.text_content() and owner.page.evaluate(picture) != third
    owner.page.locator("#pdf-next").click()
    owner.page.locator("#pdf-page", has_text="3 / 3").wait_for()
    assert owner.page.evaluate(picture) == third, "page 3 drawn alone is the picture two quick presses showed"
    owner.goto(f"{client.path}numbers/{versions[0]}/", shot=f"j04-07-{size}-client-report-version")
    assert SUMMARY in owner.body(), "the summary sent with the report is shown with it"
    owner.goto(f"{client.path}documents/bank/", shot=f"j04-08-{size}-client-bank-folder")
    assert "για την τράπεζα" in owner.body()

    # 31 days later (the database's clock for these files), the sweep's pass removes both.
    docs = [
        r[0]
        for r in stack.rows(
            f"SELECT document_id FROM publishing_submission WHERE id IN ('{folder_sub}', '{bank_sub}')"
        )
    ]
    ids = ", ".join(f"'{d}'" for d in docs)
    stack.psql(
        f"UPDATE documents_document SET created_at = created_at - interval '31 days', "
        f"scanned_at = scanned_at - interval '31 days', relay_from = relay_from - interval '31 days' "
        f"WHERE id IN ({ids})"
    )
    stack.sweep(client.id)
    purged = stack.rows(f"SELECT id FROM documents_document WHERE id IN ({ids}) AND purged_at IS NOT NULL")
    assert len(purged) == 2, "both shelves' copies left the server after their 30 days"

    for doc in docs:
        for path in (f"{client.path}documents/{doc}/download/", f"{client.path}documents/{doc}/view/"):
            status, text = owner.fetch(path, method="GET")
            assert status == 410 and GONE in str(text), (path, status, str(text)[:200])
    response = owner.goto(reader_url, expect=None)
    owner.shoot(f"j04-09-{size}-client-report-gone")
    assert response.status == 410 and GONE in owner.body(), (response.status, owner.body()[:300])
    owner.goto(f"{client.path}documents/", shot=f"j04-10-{size}-client-folder-after-30-days")
    status, text = owner.fetch(f"{client.path}numbers/{versions[0]}/", method="GET")
    assert SUMMARY not in str(text), "the words sent with a report leave with its file"
