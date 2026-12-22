"""Journey 14 (FEATURES_2026-10-20.md, 3): a report the office published waits unopened on the client's
office page with «Διαθέσιμο έως», and through the API; once the owner reads it, it leaves the list. The client is
not told anything about it."""

import pytest

from .flows import api, make_key, publish_report

TITLE = "Ισοζύγιο Σεπτεμβρίου 2026 (journey 14)"


@pytest.mark.parametrize("size", ["phone"])
def test_the_office_sees_which_of_its_files_nobody_opened(size, office, make_client, stack):
    client = make_client(size)
    desk, owner = office.admin, client.owner
    _key_id, key = make_key(desk, "SYNTHETIC βοηθός (journey 14)", ["clients:read"])
    version, document = publish_report(stack, desk, client, TITLE)
    stack.wait_jobs()

    def told():  # the owner's notices and emails: the publication's own, and nothing about it being unopened
        return (
            stack.psql(
                f"SELECT count(*) FROM notifications_notification n JOIN accounts_person p ON "
                f"p.id = n.recipient_id WHERE p.email = '{client.owner_email}'"
            ),
            sum(client.owner_email in to for to, _subject, _text in stack.mails()),
        )

    before = told()

    desk.goto(f"/b/{client.id}/office/#unopened", shot=f"j14-01-{size}-office-sees-unopened")
    section = desk.page.locator("#unopened").inner_text()
    assert TITLE in section and "Διαθέσιμο έως" in section, section
    status, body, _ = api(key, "GET", f"/api/office/clients/{client.afm}/")
    assert status == 200 and body["unopened_count"] == 1 and body["unopened"][0]["title"] == TITLE, body

    owner.goto(f"{client.path}numbers/{version}/", shot=f"j14-02-{size}-owner-reads-the-report")
    stack.wait_jobs()
    desk.goto(f"/b/{client.id}/office/#unopened", shot=f"j14-03-{size}-office-list-after-reading")
    assert TITLE not in desk.page.locator("#unopened").inner_text()
    status, body, _ = api(key, "GET", f"/api/office/clients/{client.afm}/")
    assert status == 200 and body["unopened_count"] == 0, body
    assert document
    stack.wait_jobs()
    assert told() == before, (before, told())  # the client is not told anything about it
