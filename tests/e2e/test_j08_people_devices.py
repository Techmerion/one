"""Journey 8: the owner invites a helper with limited rights (documents and messages); the helper activates and sees
neither payroll nor what the rights leave out, not even by typing the addresses; the owner locks the helper's device
(«Κλείδωμα»); the locked device is refused; a device link made before the lock was cancelled by it; a link made
after it makes a new device."""

from datetime import date, timedelta

import pytest

from .browser import Device
from .conftest import SIZES
from .flows import SUBMIT, publish_report
from .test_j06_deadlines import rf

CANCELLED = "ακυρώθηκε στις"  # a link the lock ended says so, with when


def device_link(desk, client, email, before):
    """A device link from the people page, as an administrator of the office issues it."""
    desk.goto(f"/b/{client.id}/people/")
    form = desk.page.locator(f"form[action='/b/{client.id}/people/extra-device/']").first
    person = form.locator("[name=person_id] option", has_text=email).get_attribute("value")
    form.locator("[name=person_id]").select_option(person)
    status, body = desk.submit(form.locator(SUBMIT), "/people/extra-device/")
    assert status == 201, body
    return body["activation_url"]


@pytest.mark.parametrize("size", SIZES)
def test_helper_rights_device_lock_and_links(size, office, make_client, stack, browser, evidence):
    client = make_client(size)
    desk, owner = office.admin, client.owner
    _version, payroll_doc = publish_report(
        stack, desk, client, "Μισθοδοσία Σεπτεμβρίου 2026", category="payroll"
    )
    _version, report_doc = publish_report(stack, desk, client, "Ισοζύγιο Σεπτεμβρίου 2026")
    fmy = desk.post(
        f"/b/{client.id}/office/obligations/create/",
        {
            "category": "fmy",
            "title": "ΦΜΥ Σεπτεμβρίου 2026",
            "amount": "412,30",
            "due_date": (date.today() + timedelta(days=12)).isoformat(),
            "code": rf("8800" + client.afm[-5:]),
        },
    )["id"]

    # The owner invites a helper: documents and messages only (the form's defaults).
    helper_email = f"helper-{client.afm}@example.test"
    owner.goto(f"{client.path}people/", shot=f"j08-01-{size}-owner-people")
    form = owner.page.locator(f"form[action='{client.path}people/invite/']")
    form.locator("[name=email]").fill(helper_email)
    form.locator("[name=role]").select_option("helper")
    before = len(stack.mails())
    status, body = owner.submit(form.locator(SUBMIT), "/people/invite/")
    assert status == 201 and body["email"], body
    owner.shoot(f"j08-02-{size}-owner-invited-helper")
    rights = stack.psql(
        f"SELECT i.rights::text FROM accounts_invitation i JOIN accounts_person p ON p.id = i.person_id "
        f"WHERE p.email = '{helper_email}'"
    )
    assert rights == '["documents", "messages"]', rights

    helper = Device(browser, evidence, "helper", size)
    try:
        landed = helper.activate(
            stack.link_for(helper_email, after=before), shot=f"j08-03-{size}-helper-activation"
        )
        assert landed.rstrip("/").endswith(client.id)
        helper.shoot(f"j08-04-{size}-helper-first-page")
        first = helper.body()
        assert "ΦΜΥ" not in first and "412,30" not in first, "payroll payments reach only the payroll right"
        helper.goto(f"{client.path}documents/", shot=f"j08-05-{size}-helper-folder")
        assert "Μισθοδοσία Σεπτεμβρίου 2026" not in helper.body()
        refused = {}
        for path in (
            "numbers/",
            f"obligations/{fmy}/",
            f"documents/{payroll_doc}/reader/",
            f"documents/{payroll_doc}/download/",
            f"documents/{report_doc}/reader/",
            "people/",
            "office/",
        ):
            status, text = helper.fetch(client.path + path, method="GET")
            refused[path] = status
        assert all(status in (403, 404) for status in refused.values()), str(refused)
        # «Η συνεργασία μας» opens for every member and shows only what each right allows (core/views.py business).
        helper.goto(f"{client.path}business/", shot=f"j08-05b-{size}-helper-business-page")

        # The owner locks the helper's device.
        device_id = stack.psql(
            f"SELECT d.id FROM accounts_device d JOIN accounts_person p ON p.id = d.person_id "
            f"WHERE p.email = '{helper_email}' AND d.revoked_at IS NULL"
        )
        early_link = device_link(desk, client, helper_email, before)  # made before the lock
        owner.goto(f"{client.path}people/")
        lock = owner.page.locator(f"form[action='{client.path}devices/{device_id}/revoke/']")
        status, body = owner.submit(lock.locator(SUBMIT), f"/devices/{device_id}/revoke/")
        assert status == 200 and body["revoked"] and body["message"] == "Η συσκευή κλειδώθηκε.", body
        owner.goto(f"{client.path}people/", shot=f"j08-06-{size}-owner-locked-helper-device")

        response = helper.goto(client.path, expect=None)
        helper.shoot(f"j08-07-{size}-helper-locked-out")
        assert response.status in (401, 403) or "/b/" not in helper.page.url, (
            response.status,
            helper.page.url,
        )
        assert "ΦΠΑ" not in helper.body() and client.name not in helper.page.title()
        status, _ = helper.fetch(
            f"{client.path}messages/send/", {"body": "Συνθετικό μήνυμα μετά το κλείδωμα"}
        )
        assert status in (401, 403), status

        refusal = helper.try_activate(early_link)
        helper.shoot(f"j08-08-{size}-helper-old-link-refused")
        assert refusal is not None, "a link made before the lock still made a device"
        assert refusal[0] == 400 and CANCELLED in refusal[1], refusal

        new_link = device_link(desk, client, helper_email, before)
        landed = helper.activate(new_link)
        assert landed.rstrip("/").endswith(client.id), landed
        helper.goto(f"{client.path}messages/", shot=f"j08-09-{size}-helper-back-with-new-link")
    finally:
        helper.close()
