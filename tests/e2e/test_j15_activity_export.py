"""Journey 15 (FEATURES_2026-10-20.md, 4): the owner downloads a report; the office's administrator exports
the client's activity from the client's office page as a CSV for Excel, which names the download; the export is in
the record itself, and a key with «activity:read» reads the same record through the API."""

import pytest

from .flows import SUBMIT, api, make_key, publish_report

TITLE = "Ισοζύγιο Σεπτεμβρίου 2026 (journey 15)"
HEADERS = "Ώρα;Ποιος;Ενέργεια;Τι;Συσκευή"  # apps/audit/activity.py HEADERS


@pytest.mark.parametrize("size", ["desktop"])
def test_the_office_exports_the_clients_activity(size, office, make_client, stack):
    client = make_client(size)
    desk, owner = office.admin, client.owner
    _version, document = publish_report(stack, desk, client, TITLE)
    status, _body = owner.fetch(f"{client.path}documents/{document}/download/", method="GET")
    assert status == 200

    desk.goto(f"/b/{client.id}/office/access/#activity", shot=f"j15-01-{size}-office-activity-card")
    form = desk.page.locator(f"form[action='/b/{client.id}/office/activity/']")
    with desk.page.expect_download(timeout=60_000) as info:
        form.locator(SUBMIT).click()
    path = info.value.path()
    raw = open(path, "rb").read()
    assert raw.startswith(b"\xef\xbb\xbf"), "Excel reads Greek only with the byte order mark"
    text = raw.decode("utf-8-sig")
    lines = text.splitlines()
    assert lines[0] == HEADERS, lines[0]
    # The download names the report as the folder does, by its title (it was the stored file name).
    assert any(client.owner_email in line and "Λήψη" in line and TITLE in line for line in lines), text[:2000]

    _key_id, key = make_key(desk, "SYNTHETIC βοηθός (journey 15)", ["clients:read", "activity:read"])
    status, body, _ = api(key, "GET", f"/api/office/clients/{client.afm}/activity/")
    assert status == 200, body
    actions = [event["action"] for event in body["events"]]
    assert "Εξαγωγή δραστηριότητας" in actions and "Λήψη" in actions, actions
    # The same record as the CSV's row: who downloaded what.
    assert [
        e
        for e in body["events"]
        if e["action"] == "Λήψη" and client.owner_email in e["who"] and TITLE in e["what"]
    ], body["events"]
