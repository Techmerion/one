"""Journey 9: on a client's office page the administrator's «Πρόσβαση γραφείου» card takes a member of staff's
access away, gives it back with chosen rights, and refuses an empty set of rights."""

from .browser import Device
from .flows import SUBMIT

EMPTY_REFUSED = "Επιλέξτε τουλάχιστον ένα δικαίωμα, ή πατήστε «Αφαίρεση»."


def test_office_access_card(office, make_client, stack, browser, evidence):
    desk = office.admin
    clerk_email = "clerk.staff@example.test"
    desk.goto("/office/staff/", shot="j09-01-office-staff")
    form = desk.page.locator("form[action='/office/staff/']")
    form.locator("[name=email]").fill(clerk_email)
    form.locator("[name=role]").select_option("staff")
    before = len(stack.mails())
    status, body = desk.submit(form.locator(SUBMIT), "/office/staff/")
    assert status == 201, body
    clerk = Device(browser, evidence, "clerk", "desktop")
    try:
        clerk.activate(stack.link_for(clerk_email, after=before))
        client = make_client("desktop")  # made after: every member of staff is given it
        clerk.goto(f"/b/{client.id}/office/", shot="j09-02-clerk-client-page")

        def card():
            desk.goto(f"/b/{client.id}/office/access/#staff-access")
            row = desk.page.locator("#staff-access details.person-access", has_text=clerk_email)
            if not row.locator("form").is_visible():
                row.locator("summary").click()
            return row

        row = card()
        desk.shoot("j09-03-office-access-card")
        assert "Χωρίς πρόσβαση" not in row.locator("summary").inner_text()
        status, body = desk.submit(row.locator("button[name=revoke]"), "/office/assignments/")
        assert body["message"] == "Η πρόσβαση αφαιρέθηκε." and body["assigned"] is False, body
        desk.shoot("j09-04-office-access-removed")
        assert "Χωρίς πρόσβαση σε αυτόν τον πελάτη" in card().locator("summary").inner_text()
        response = clerk.goto(f"/b/{client.id}/office/", expect=None)
        assert response.status in (403, 404), response.status
        clerk.goto("/office/", shot="j09-05-clerk-start-without-client")
        assert client.name not in clerk.body()

        # Back, with messages and documents only.
        row = card()
        for box in row.locator("input[name=rights]").all():
            if box.get_attribute("value") not in ("messages", "documents"):
                box.uncheck()
            else:
                box.check()
        status, body = desk.submit(row.locator(SUBMIT).first, "/office/assignments/")
        assert status == 201 and body["assigned"] is True, body
        if body.get("activation_url"):  # this device had lost the client: a link brings it back
            clerk.activate(body["activation_url"])
        desk.shoot("j09-06-office-access-given-back")
        summary = card().locator("summary").inner_text()
        assert "Χωρίς πρόσβαση" not in summary, summary
        rights = stack.psql(
            f"SELECT m.rights::text FROM businesses_membership m JOIN accounts_person p ON "
            f"p.id = m.person_id WHERE p.email = '{clerk_email}' AND m.business_id = '{client.id}' "
            "AND m.active"
        )
        assert rights == '["documents", "messages"]', rights
        clerk.goto(f"/b/{client.id}/office/", shot="j09-07-clerk-back-on-client")
        status, _ = clerk.fetch(f"/b/{client.id}/numbers/", method="GET")
        assert status in (403, 404), "without the reports right the numbers stay closed"

        # No rights at all is refused, with the words the page shows.
        row = card()
        for box in row.locator("input[name=rights]").all():
            box.uncheck()
        status, body = desk.submit(row.locator(SUBMIT).first, "/office/assignments/", expect_ok=False)
        assert status == 400 and body.get("message") == EMPTY_REFUSED, (status, body)
        desk.page.wait_for_timeout(300)
        desk.shoot("j09-08-office-access-empty-refused")
        assert EMPTY_REFUSED in desk.feedback()
    finally:
        clerk.close()
