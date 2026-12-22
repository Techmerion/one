"""Journey 13 (FEATURES_2026-10-20.md, 2): the owner invites a helper; when the helper activates, the owner
is told; the owner locks the helper's device and is told of that too; «Πρόσφατες αλλαγές» on «Άνθρωποι & συσκευές»
names the person and the change; the office is not told."""

import pytest

from .browser import Device
from .flows import SUBMIT

ADDED = "ενεργοποίησε την πρόσβασή του"  # security.THEIRS["person_added"]
LOCKED = "Κλειδώθηκε συσκευή προσώπου της επιχείρησής σας"  # security.THEIRS["device_locked"]
BY_YOU = "Την αλλαγή την κάνατε εσείς."  # security.BY_THEM["owner"]


@pytest.mark.parametrize("size", ["desktop"])
def test_the_owner_is_told_of_each_change_to_who_opens_the_business(
    size, office, make_client, stack, browser, evidence
):
    client = make_client(size)
    desk, owner = office.admin, client.owner
    helper_email = f"helper13-{client.afm}@example.test"
    owner.goto(f"{client.path}people/")
    form = owner.page.locator(f"form[action='{client.path}people/invite/']")
    form.locator("[name=email]").fill(helper_email)
    form.locator("[name=role]").select_option("helper")
    before = len(stack.mails())
    status, body = owner.submit(form.locator(SUBMIT), "/people/invite/")
    assert status == 201, body

    helper = Device(browser, evidence, "helper (journey 13)", size)
    try:
        helper.activate(stack.link_for(helper_email, after=before))
        stack.wait_jobs()
        owner.goto(f"{client.path}notifications/", shot=f"j13-01-{size}-owner-told-person-added")
        assert owner.body().count(ADDED) == 1

        device_id = stack.psql(
            f"SELECT d.id FROM accounts_device d JOIN accounts_person p ON p.id = d.person_id "
            f"WHERE p.email = '{helper_email}' AND d.revoked_at IS NULL"
        )
        owner.goto(f"{client.path}people/")
        lock = owner.page.locator(f"form[action='{client.path}devices/{device_id}/revoke/']")
        status, body = owner.submit(lock.locator(SUBMIT), f"/devices/{device_id}/revoke/")
        assert status == 200, body
        stack.wait_jobs()
        owner.goto(f"{client.path}notifications/", shot=f"j13-02-{size}-owner-told-device-locked")
        page = owner.body()
        assert page.count(LOCKED) == 1 and BY_YOU in page and helper_email not in page, (
            "notices name the role, never the email"
        )

        owner.goto(f"{client.path}people/", shot=f"j13-03-{size}-owner-recent-changes")
        # Each change's own row names the helper, not only the page.
        rows = owner.page.locator("#recent-changes .list-row").all_inner_texts()
        for change in ("Νέο πρόσωπο", "Κλείδωμα συσκευής"):
            assert [row for row in rows if change in row and helper_email in row], (change, rows)

        desk.goto(f"/b/{client.id}/notifications/", shot=f"j13-04-{size}-office-not-told")
        assert ADDED not in desk.body() and LOCKED not in desk.body()
    finally:
        helper.close()
