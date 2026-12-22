"""SECURITY: notices of every change to who opens a business (apps/notifications/security.py). The owner is told of
each change and the person concerned of changes to their own devices and rights, once each; «Πρόσφατες αλλαγές» on the
people page names whom each was about; the office giving, changing or taking a member of its staff's access (its
assistant's too) is told to the owner as well, its people's devices are not; the office is not told (its «Αποστολές»
show who and what to administrators only), and its agent reads how many changes each client had in the last 7 days.
Through the app's own views and the office's API. Synthetic data."""

import re
from datetime import timedelta
from django.core import mail
from django.utils import timezone
from apps.audit.models import AuditEvent
from apps.businesses.models import FirmStaff, Membership
from apps.businesses.services import deactivate_staff, provision_business, reinstate_staff
from apps.notifications.models import Notification
from apps.notifications.security import lines, recent
from core.tenancy import tenant_context
from tests.rules.test_office_api import api, key
from tests.rules.test_office_mcp import call, connector
from tests.support import world
from tests.support.acts import page, post, set_rights
from tests.rules.test_device import invite
from tests.support.ceremony import JSON, Browser, device_link, link_parts
from tests.support.outbox import deliver, notices
from tests.support.world import AFM, NO_PAYROLL

WHEN = r"\d{2}/\d{2}/\d{4} \d{2}:\d{2}"
LABEL = "SYNTHETIC-LABEL phone"  # what whoever held the link typed: never in a notice
SEE = r"Δείτε ποιο πρόσωπο στα «Άνθρωποι & συσκευές», στις «Πρόσφατες αλλαγές»\."


def told(cast, business=None):
    """{person id: [(text, path)]}: each person's in-app security notices at a business (A unless named)."""
    business = business or cast.A
    with tenant_context(business.id):
        rows = Notification.objects.filter(event_key__startswith="security:", channel="inapp").order_by(
            "created_at"
        )
        result = {}
        for row in rows:
            result.setdefault(row.recipient_id, []).append((row.action_text, row.path))
        return result


def of(cast, label, business=None):
    return told(cast, business).get(cast.people[label].pk, [])


def changes(business):
    """The client's audit records marked as security changes, by kind."""
    with tenant_context(business.id):
        return sorted(
            AuditEvent.objects.filter(metadata__has_key="security").values_list(
                "metadata__security", flat=True
            )
        )


def nothing_secret(cast, *extra):
    """No notice anywhere carries a link, an address, a device's name or anything else in `extra`."""
    for business in (cast.A, cast.B, cast.C):
        with tenant_context(business.id):
            texts = list(
                Notification.objects.filter(event_key__startswith="security:").values_list(
                    "action_text", "path"
                )
            )
        for text, path in texts:
            assert "http" not in text and "@" not in text and "#" not in path, text
            assert path.startswith(f"/b/{business.id}/") and path.endswith(("/people/", "/notifications/"))
            for word in (LABEL, *extra):
                assert word not in text


def _newcomer(cast):
    """The person a link from `invite` brought in."""
    with tenant_context(cast.A.id):
        return (
            Membership.objects.select_related("person")
            .get(role="helper", person__email__startswith="invitee")
            .person
        )


def also_at_b(cast, label="owner_a", role="representative"):
    """`label` is also one of client B's own people, on the same device."""
    world.member(cast.B, cast.people[label], role, NO_PAYROLL)


def link_for(cast, person):
    """The office's link for another device of `person`, one of client A's people outside the cast."""
    response = cast.client("admin").post(
        cast.page(cast.A, "people/extra-device/"), {"person_id": person.pk}, headers=JSON
    )
    assert response.status_code == 201, response.content
    return link_parts(response.json()["activation_url"])


# A person added: their link accepted ---------------------------------------------------------------------------------


def test_a_person_added_is_told_to_the_owner_and_to_the_person_and_never_to_the_office(cast):
    invitation_id, token = invite(cast)
    browser = Browser()
    response, _ = browser.activate(invitation_id, token, label=LABEL)
    assert response.status_code == 200, response.content
    newcomer = _newcomer(cast)
    owner = of(cast, "owner_a")
    assert len(owner) == 1
    text, path = owner[0]
    assert re.fullmatch(
        r"Νέο πρόσωπο στην επιχείρησή σας \(Βοηθός\) ενεργοποίησε την πρόσβασή του στις "
        + WHEN
        + r"\. "
        + SEE,
        text,
    ), text
    assert path == cast.page(cast.A, "people/")
    [(mine, where)] = told(cast)[newcomer.pk]
    assert re.fullmatch(
        r"Η πρόσβασή σας στην επιχείρηση ενεργοποιήθηκε στις "
        + WHEN
        + r"\. Αν δεν το κάνατε εσείς, καλέστε αμέσως το γραφείο\.",
        mine,
    ), mine
    assert where == cast.page(cast.A, "notifications/")
    assert set(told(cast)) == {cast.owner_a.pk, newcomer.pk}  # not the office, not the other client people
    assert told(cast, cast.B) == {}
    nothing_secret(cast, newcomer.email)
    assert changes(cast.A) == ["person_added"]
    page = browser.get(cast.page(cast.A, "notifications/")).content.decode()
    assert "Η πρόσβασή σας στην επιχείρηση ενεργοποιήθηκε" in page and "Ασφάλεια" in page


def test_each_person_hears_of_a_change_once_by_every_channel_they_use(cast):
    invitation_id, token = invite(cast)
    assert Browser().activate(invitation_id, token)[0].status_code == 200
    with tenant_context(cast.A.id):
        rows = list(
            Notification.objects.filter(event_key__startswith="security:").values_list(
                "recipient_id", "event_key", "channel"
            )
        )
    assert len({key for _who, key, _channel in rows}) == 1  # one change
    per_person = {}
    for who, _key, channel in rows:
        per_person.setdefault(who, []).append(channel)
    assert len(per_person) == 2 and all(
        sorted(channels) == ["email", "inapp"] for channels in per_person.values()
    )
    mail.outbox.clear()
    deliver(cast, real=True)  # the app's own email adapter
    sent = [message for message in mail.outbox if message.subject == "Τεκμήριον — Απαιτείται ενέργεια"]
    assert sorted(address for message in sent for address in message.to) == sorted(
        [cast.owner_a.email, _newcomer(cast).email]
    )
    for message in sent:
        assert "στις" in message.body and "http" not in message.body.split("\n\n—\n")[0]
        assert LABEL not in message.body


def test_the_owners_own_first_activation_is_one_notice_to_them(cast):
    business, invitation, token = provision_business(
        cast.admin, cast.devices["admin"], "SYNTHETIC Delta", "094000009", world.unique_email("owner")
    )
    response, _ = Browser().activate(invitation.id, token, label=LABEL)
    assert response.status_code == 200, response.content
    with tenant_context(business.id):
        rows = list(
            Notification.objects.filter(event_key__startswith="security:", channel="inapp").values_list(
                "recipient_id", "action_text", "path"
            )
        )
        owner = Membership.objects.get(role="owner").person_id
    assert len(rows) == 1 and rows[0][0] == owner
    assert rows[0][1].startswith("Η πρόσβασή σας στην επιχείρηση ενεργοποιήθηκε στις ")
    assert rows[0][2] == f"/b/{business.id}/people/"


# A device activated, or one that replaces lost ones -----------------------------------------------------------------


def test_another_device_of_a_person_is_told_without_its_name(cast):
    invitation_id, token = device_link(cast, "helper")
    response, _ = Browser().activate(invitation_id, token, label=LABEL)
    assert response.status_code == 200, response.content
    [(text, _path)] = of(cast, "owner_a")
    assert re.fullmatch(
        r"Ενεργοποιήθηκε νέα συσκευή προσώπου της επιχείρησής σας \(Βοηθός\) στις " + WHEN + r"\. " + SEE,
        text,
    ), text
    [(mine, _where)] = of(cast, "helper")
    assert mine.startswith("Ενεργοποιήθηκε νέα συσκευή σας στις ") and "καλέστε αμέσως το γραφείο" in mine
    assert of(cast, "admin") == [] and of(cast, "rep") == []
    nothing_secret(cast, cast.helper.email)
    assert changes(cast.A) == ["device_activated"]


def test_a_device_of_another_client_is_told_once_where_it_starts_opening_the_business(cast):
    email = world.unique_email("invitee")
    browser = Browser()
    first_id, first_token = invite(cast, by="owner_b", business="B", email=email)
    assert browser.activate(first_id, first_token)[0].status_code == 200  # the browser is their device, at B
    second_id, second_token = invite(cast, by="admin", email=email)  # someone B knows: the office's link
    assert browser.activate(second_id, second_token)[0].status_code == 200  # the same device now opens A too
    newcomer = _newcomer(cast)
    [(text, _path)] = of(cast, "owner_a")
    assert text.startswith("Νέο πρόσωπο στην επιχείρησή σας (Βοηθός) ενεργοποίησε την πρόσβασή του στις ")
    # B's owner made that key, so the office's link locked it: the person is told here, A's owner is not, as that key
    # never opened A
    assert len(told(cast)[newcomer.pk]) == 2
    assert any(
        "Κλειδώθηκε μια συσκευή σας" in text and "το γραφείο" in text for text, _ in told(cast)[newcomer.pk]
    )
    assert changes(cast.A) == ["device_locked", "person_added"]
    third_id, third_token = link_for(cast, newcomer)
    assert browser.activate(third_id, third_token)[0].status_code == 200  # a device that already opens A
    assert len(of(cast, "owner_a")) == 1 and len(told(cast)[newcomer.pk]) == 2  # nothing changed: nobody told
    assert changes(cast.A) == ["device_locked", "person_added"]


def test_a_link_after_a_lock_makes_a_new_device_told_as_new(cast):
    """A locked device never opens again: the same browser, given a newer link, is a new device."""
    invitation_id, token = invite(cast)
    browser = Browser()
    response, _ = browser.activate(invitation_id, token, label=LABEL)
    assert response.status_code == 200, response.content
    newcomer = _newcomer(cast)
    assert post(cast, "owner_a", f"devices/{response.json()['device_id']}/revoke/").status_code == 200
    again_id, again_token = link_for(cast, newcomer)
    again = browser.activate(again_id, again_token)[0]
    assert again.status_code == 200 and again.json()["device_id"] != response.json()["device_id"]
    owner = of(cast, "owner_a")
    assert len(owner) == 3 and not any(
        "ανοίγει ξανά" in text for text, _path in owner
    )  # added, locked, new device
    assert changes(cast.A) == ["device_activated", "device_locked", "person_added"]
    nothing_secret(cast, newcomer.email)


def test_a_replacement_is_told_at_every_client_it_reaches_and_to_the_person_once(cast):
    also_at_b(cast)
    _item, secret = key(cast)  # the assistant, given A and B: each owner is told of that first
    invitation_id, token = device_link(cast, "owner_a", replace=True)
    browser = Browser()
    response, _ = browser.activate(invitation_id, token, label=LABEL)
    assert response.status_code == 200, response.content
    [_assistant, (mine, path)] = of(cast, "owner_a")  # the owner is the person: one notice, not two
    assert mine.startswith("Ενεργοποιήθηκε νέα συσκευή σας στις ") and "στη θέση χαμένης συσκευής·" in mine
    assert path == cast.page(cast.A, "people/")
    [_assistant, (theirs, _path)] = of(cast, "owner_b", cast.B)
    assert re.fullmatch(
        r"Ενεργοποιήθηκε νέα συσκευή προσώπου της επιχείρησής σας \(Εκπρόσωπος\) στις "
        + WHEN
        + r", στη θέση χαμένης συσκευής· οι προηγούμενες συσκευές του κλειδώθηκαν\. "
        + SEE,
        theirs,
    ), theirs
    assert of(cast, "owner_a", cast.B) == []  # told where the link was used
    assert changes(cast.A) == ["device_replaced", "office_access_given"] and changes(cast.B) == [
        "device_replaced",
        "office_access_given",
    ]
    counted = {
        row["afm"]: row["security_changes"]
        for row in api(secret).get("/api/office/clients/").json()["clients"]
    }
    assert counted == {AFM["A"]: 2, AFM["B"]: 2}
    nothing_secret(cast)
    # Who it was, for the owners on «Άνθρωποι & συσκευές»: carried over to B by itself.
    [line, _assistant] = browser.get(cast.page(cast.A, "people/")).context[
        "changes"
    ]  # their old devices are locked
    assert (line["what"], line["whom"], line["by"]) == (
        "Νέα συσκευή στη θέση χαμένης",
        cast.owner_a.email,
        "Από το ίδιο το πρόσωπο",
    )
    [line, _assistant] = page(cast, "owner_b", "people/", cast.B).context["changes"]
    assert (line["whom"], line["role"], line["by"]) == (
        cast.owner_a.email,
        "representative",
        "Αυτόματα, από αλλαγή σε άλλη επιχείρηση",
    )


# Rights changed, a person removed
# -------------------------------------------------------------------------------------


def test_rights_changed_by_the_owner_or_the_office_say_who_made_the_change(cast):
    helper = cast.members[("helper", "A")].id
    assert post(cast, "owner_a", f"people/{helper}/rights/", {"rights": ["documents"]}).status_code == 200
    [(text, _path)] = of(cast, "owner_a")
    assert re.fullmatch(
        r"Άλλαξε τι βλέπει ένα πρόσωπο της επιχείρησής σας \(Βοηθός\), στις "
        + WHEN
        + r"\. Την αλλαγή την κάνατε εσείς\. "
        + SEE,
        text,
    ), text
    [(mine, where)] = of(cast, "helper")
    assert re.fullmatch(
        r"Άλλαξε τι βλέπετε στην επιχείρηση, στις " + WHEN + r"\. Την αλλαγή την έκανε ο ιδιοκτήτης "
        r"της επιχείρησης\. Αν δεν το περιμένατε, καλέστε το γραφείο\.",
        mine,
    ), mine
    assert where == cast.page(cast.A, "notifications/")
    assert (
        post(cast, "admin", f"people/{helper}/rights/", {"rights": ["documents", "messages"]}).status_code
        == 200
    )
    assert "Την αλλαγή την έκανε το γραφείο." in of(cast, "owner_a")[1][0]
    assert "Την αλλαγή την έκανε το γραφείο." in of(cast, "helper")[1][0]
    assert of(cast, "admin") == [] and of(cast, "clerk") == []
    assert changes(cast.A) == ["rights_changed", "rights_changed"]


def test_the_same_rights_again_are_no_change(cast):
    helper = cast.members[("helper", "A")].id
    assert (
        post(cast, "owner_a", f"people/{helper}/rights/", {"rights": ["messages", "documents"]}).status_code
        == 200
    )
    assert told(cast) == {} and changes(cast.A) == []


def test_a_person_removed_is_told_to_the_owner_not_to_the_person(cast):
    rep = cast.members[("rep", "A")].id
    assert (
        post(cast, "owner_a", f"people/{rep}/rights/", {"rights": ["documents"], "revoke": True}).status_code
        == 200
    )
    [(text, _path)] = of(cast, "owner_a")
    assert re.fullmatch(
        r"Τέλος πρόσβασης για ένα πρόσωπο της επιχείρησής σας \(Εκπρόσωπος\), στις "
        + WHEN
        + r"\. Την αλλαγή την κάνατε εσείς\. "
        + SEE,
        text,
    ), text
    assert of(cast, "rep") == []
    assert changes(cast.A) == ["person_removed"]


# A device locked («Κλείδωμα»)
# -------------------------------------------------------------------------------------------


def test_a_device_locked_by_the_owner_is_told_to_the_owner_and_to_its_person_once(cast):
    device = cast.devices["helper"]
    assert post(cast, "owner_a", f"devices/{device.id}/revoke/").status_code == 200
    [(text, _path)] = of(cast, "owner_a")
    assert re.fullmatch(
        r"Κλειδώθηκε συσκευή προσώπου της επιχείρησής σας \(Βοηθός\) στις "
        + WHEN
        + r"· δεν ανοίγει πια την επιχείρηση\. Την αλλαγή την κάνατε εσείς\. "
        + SEE,
        text,
    ), text
    [(mine, _where)] = of(cast, "helper")
    assert mine.startswith("Κλειδώθηκε μια συσκευή σας στις ") and "ο ιδιοκτήτης της επιχείρησης" in mine
    assert (
        post(cast, "owner_a", f"devices/{device.id}/revoke/").status_code == 200
    )  # already locked: no change
    assert len(of(cast, "owner_a")) == 1 and len(of(cast, "helper")) == 1
    nothing_secret(cast, "helper phone")
    assert changes(cast.A) == ["device_locked"]


PIN_LOCK = r"Κλειδώθηκε αυτόματα, μετά από 5 λάθος PIN στη συσκευή\. "


def test_five_wrong_pins_lock_a_device_and_say_so_to_its_person_once_and_to_each_owner(cast):
    """The fifth wrong PIN in a row locks the device. Nobody made that lock: the notices say what
    did, to the person once and to the owner of each client the device opened."""
    also_at_b(cast, "helper")
    tried = Browser()
    tried.client.cookies["device_key"] = cast.keys["helper"]  # the helper's phone, in someone else's hands
    assert [tried.sign_in("000000").json()["error"] for _ in range(5)] == ["wrong_pin"] * 4 + [
        "device_locked_pin"
    ]
    [(text, _path)] = of(cast, "owner_a")
    assert re.fullmatch(
        r"Κλειδώθηκε συσκευή προσώπου της επιχείρησής σας \(Βοηθός\) στις "
        + WHEN
        + r"· δεν ανοίγει πια την επιχείρηση\. "
        + PIN_LOCK
        + SEE,
        text,
    ), text
    [(theirs, _path)] = of(cast, "owner_b", cast.B)
    assert theirs.startswith("Κλειδώθηκε συσκευή προσώπου της επιχείρησής σας (Εκπρόσωπος) στις ")
    assert "μετά από 5 λάθος PIN" in theirs
    [(mine, _where)] = of(cast, "helper") + of(cast, "helper", cast.B)  # told once, at one of the two
    assert re.fullmatch(
        r"Κλειδώθηκε μια συσκευή σας στις "
        + WHEN
        + r"· δεν ανοίγει πια την επιχείρηση\. "
        + PIN_LOCK
        + r"Αν δεν το περιμένατε, καλέστε το γραφείο\.",
        mine,
    ), mine
    assert changes(cast.A) == ["device_locked"] and changes(cast.B) == ["device_locked"]
    [line] = page(cast, "owner_a", "people/").context["changes"]
    assert (line["what"], line["whom"], line["by"]) == (
        "Κλείδωμα συσκευής",
        cast.helper.email,
        "Αυτόματα, μετά από 5 λάθος PIN",
    )
    nothing_secret(cast, "helper phone", "000000", world.PIN)


def test_the_end_of_passkeys_locks_each_passkey_device_and_says_what_to_do(cast):
    """Migration 0021 locks each device that still signs in with one;
    the sweep records the lock at each client of its person. The person, once, and each owner are told why, and that a
    new link from the office activates the device again, with a PIN."""
    import io
    from importlib import import_module
    from django.apps import apps
    from django.core.management import call_command
    from apps.accounts.models import Device

    old = cast.devices["rep"]
    Device.objects.filter(id=old.id).update(key_type="webauthn")  # as every device was before
    import_module("apps.accounts.migrations.0021_pin_devices").lock_passkey_devices(apps, None)
    locked = Device.objects.get(id=old.id)
    assert locked.revoked_at and locked.unrecorded == "device_locked"
    assert not Device.objects.get(id=cast.devices["helper"].id).revoked_at  # a device with its PIN stays
    call_command("sweep", business=[str(cast.A.id)], stdout=io.StringIO(), stderr=io.StringIO())
    ended = (
        r"Κλειδώθηκε αυτόματα: το One δεν συνδέεται πια με κλειδί πρόσβασης\. Με νέο σύνδεσμο από το γραφείο η "
        r"συσκευή ενεργοποιείται ξανά, με PIN\. "
    )
    [(text, _path)] = of(cast, "owner_a")
    assert re.fullmatch(
        r"Κλειδώθηκε συσκευή προσώπου της επιχείρησής σας \(Εκπρόσωπος\) στις "
        + WHEN
        + r"· δεν ανοίγει πια την επιχείρηση\. "
        + ended
        + SEE,
        text,
    ), text
    [(mine, _where)] = of(cast, "rep")
    assert mine.startswith("Κλειδώθηκε μια συσκευή σας στις ") and re.search(ended, mine), mine
    assert not Device.objects.get(id=old.id).unrecorded
    [line] = page(cast, "owner_a", "people/").context["changes"]
    assert line["by"] == "Αυτόματα, με το τέλος των κλειδιών πρόσβασης"
    assert cast.client("rep").get(cast.page(cast.A), headers=JSON).status_code == 401


def test_an_owner_locking_their_own_device_is_told_at_each_client_it_opened(cast):
    also_at_b(cast)
    _item, secret = key(cast)  # the assistant, given A and B: each owner is told of that first
    assert post(cast, "owner_a", f"devices/{cast.devices['owner_a'].id}/revoke/").status_code == 200
    [_assistant, (mine, _path)] = of(cast, "owner_a")
    assert re.fullmatch(
        r"Κλειδώθηκε μια συσκευή σας στις " + WHEN + r"· δεν ανοίγει πια την επιχείρηση\. "
        r"Αν δεν το κάνατε εσείς, καλέστε αμέσως το γραφείο\.",
        mine,
    ), mine  # their own act
    [_assistant, (theirs, _path)] = of(cast, "owner_b", cast.B)
    assert theirs.startswith("Κλειδώθηκε συσκευή προσώπου της επιχείρησής σας (Εκπρόσωπος) στις ")
    assert "Την αλλαγή την έκανε το ίδιο το πρόσωπο." in theirs
    assert of(cast, "owner_a", cast.B) == []
    assert changes(cast.A) == ["device_locked", "office_access_given"] and changes(cast.B) == [
        "device_locked",
        "office_access_given",
    ]
    counted = {
        row["afm"]: row["security_changes"]
        for row in api(secret).get("/api/office/clients/").json()["clients"]
    }
    assert counted == {AFM["A"]: 2, AFM["B"]: 2}


def test_a_lock_everywhere_that_a_restart_cut_short_is_finished_by_the_sweep_once(cast, monkeypatch):
    """The other clients were recorded after the lock committed, in the request; a restart in between left
    them without the record and their owners untold, for good."""
    import io
    from django.core.management import call_command
    from apps.accounts import services as accounts
    from apps.accounts.models import Device

    also_at_b(cast)
    finish = accounts.recorded_elsewhere
    monkeypatch.setattr(
        accounts, "recorded_elsewhere", lambda device, **kw: None
    )  # the worker restarted here
    assert post(cast, "owner_a", f"devices/{cast.devices['owner_a'].id}/revoke/").status_code == 200
    assert Device.objects.get(id=cast.devices["owner_a"].id).unrecorded
    assert changes(cast.B) == []
    monkeypatch.setattr(accounts, "recorded_elsewhere", finish)
    for _ in range(2):
        call_command("sweep", business=[str(cast.B.id)], stdout=io.StringIO(), stderr=io.StringIO())
    assert changes(cast.A) == ["device_locked"] and changes(cast.B) == ["device_locked"]  # once each
    assert len(of(cast, "owner_b", cast.B)) == 1
    assert not Device.objects.get(id=cast.devices["owner_a"].id).unrecorded


def test_a_lock_at_one_business_is_recorded_at_the_persons_other_businesses(cast):
    """A device is its person's key: B's owner locking it locks it at A too, and A records it."""
    also_at_b(cast)
    device = cast.devices["owner_a"]
    assert post(cast, "owner_b", f"devices/{device.id}/revoke/", business=cast.B).status_code == 200
    assert changes(cast.B) == ["device_locked"] and len(of(cast, "owner_b", cast.B)) == 1
    assert changes(cast.A) == ["device_locked"] and of(cast, "owner_a") == []  # the person, told at B
    assert cast.client("owner_a").get(cast.page(cast.A), headers=JSON).status_code == 401


def test_an_owner_cannot_lock_an_office_device_and_nobody_is_told(cast):
    response = post(cast, "owner_a", f"devices/{cast.devices['clerk'].id}/revoke/")
    assert response.status_code == 403 and response.json()["error"] == "office_device"
    assert of(cast, "owner_a") == [] and of(cast, "clerk") == [] and changes(cast.A) == []


def test_the_offices_own_devices_and_its_firms_staff_changes_are_told_to_nobody_and_not_counted(cast):
    """What stays the office's matter: a new device of a member of staff, at the client where its link was used and
    carried to every other client they handle (one new laptop would tell the owner of each), or one replacing lost
    ones; a lock the office makes of its own people's devices; and deactivating or reinstating a member of staff, which
    the firm records once, not at each client."""
    assert post(cast, "admin", f"devices/{cast.devices['clerk'].id}/revoke/").status_code == 200
    clerk = FirmStaff.objects.get(firm=cast.firm, person=cast.clerk)
    deactivate_staff(cast.admin, clerk.id, cast.devices["admin"])
    reinstate_staff(cast.admin, clerk.id, device=cast.devices["admin"])
    invitation_id, token = device_link(cast, "admin", by="admin")  # a new laptop, at A
    assert Browser().activate(invitation_id, token, label=LABEL)[0].status_code == 200
    invitation_id, token = device_link(cast, "admin", by="admin", replace=True)  # one replacing the lost ones
    assert Browser().activate(invitation_id, token)[0].status_code == 200
    for business in (cast.A, cast.B):
        assert told(cast, business) == {} and changes(business) == []
        with tenant_context(business.id):
            assert recent() == 0


# The office's own staff at the business ----------------------------------


def assign(cast, staff, business, **data):
    """«Πρόσβαση γραφείου» on the client's page, as its administrator sends it."""
    response = cast.client("admin").post(
        "/office/assignments/",
        {"staff_id": str(staff.id), "business_id": str(business.id), **data},
        content_type="application/json",
        headers=JSON,
    )
    assert response.status_code in (200, 201), response.content


def test_the_office_giving_changing_or_taking_a_members_access_is_told_to_the_owner_alone(cast):
    clerk = FirmStaff.objects.get(firm=cast.firm, person=cast.clerk)
    assign(cast, clerk, cast.B, rights=["documents", "messages"])  # given client B
    [(text, path)] = of(cast, "owner_b", cast.B)
    assert re.fullmatch(
        r"Το γραφείο έδωσε πρόσβαση στην επιχείρησή σας σε ένα μέλος του, στις " + WHEN + r"\. " + SEE, text
    ), text
    assert path == cast.page(cast.B, "people/") and changes(cast.B) == ["office_access_given"]
    assign(cast, clerk, cast.A, rights=["documents", "messages"])  # what they see at A narrowed
    assign(cast, clerk, cast.A, rights=["documents", "messages"])  # the same rights again: no change
    assign(cast, clerk, cast.A, revoke=True)  # taken from A
    [(changed, _path), (removed, _path)] = of(cast, "owner_a")
    assert re.fullmatch(
        r"Το γραφείο άλλαξε τι βλέπει ένα μέλος του στην επιχείρησή σας, στις " + WHEN + r"\. " + SEE, changed
    ), changed
    assert re.fullmatch(
        r"Το γραφείο αφαίρεσε την πρόσβαση ενός μέλους του στην επιχείρησή σας, στις " + WHEN + r"\. " + SEE,
        removed,
    ), removed
    assert changes(cast.A) == ["office_access_removed", "office_rights_changed"]
    # The owners alone: never the member of staff, the rest of the office or the client's other people.
    assert set(told(cast)) == {cast.owner_a.pk} and set(told(cast, cast.B)) == {cast.owner_b.pk}
    nothing_secret(cast, cast.clerk.email)
    # Who it was, on «Άνθρωποι & συσκευές», whose «Άνθρωποι» already list the office's people by email.
    shown = page(cast, "owner_a", "people/")
    assert [(line["what"], line["whom"], line["role"], line["by"]) for line in shown.context["changes"]] == [
        (
            "Τέλος πρόσβασης μέλους του γραφείου",
            cast.clerk.email,
            "staff",
            "Από το γραφείο · " + cast.admin.email,
        ),
        (
            "Άλλαξε τι βλέπει μέλος του γραφείου",
            cast.clerk.email,
            "staff",
            "Από το γραφείο · " + cast.admin.email,
        ),
    ]
    assert cast.clerk.email in shown.content.decode().split('id="recent-changes"')[0]


def test_the_assistant_given_every_client_is_told_to_each_owner_once_and_counted_at_once(cast):
    assert cast.client("admin").get("/office/").status_code == 200  # the office's numbers counted before
    _item, secret = key(cast, ["clients:read"])  # the first key brings the assistant, given every client
    for business, owner in ((cast.A, "owner_a"), (cast.B, "owner_b")):
        [(text, _path)] = of(cast, owner, business)
        assert text.startswith("Το γραφείο έδωσε πρόσβαση στην επιχείρησή σας σε ένα μέλος του, στις "), text
        assert changes(business) == ["office_access_given"]
    key(cast, ["clients:read"])  # a second key: the assistant has every client already
    assert len(of(cast, "owner_a")) == 1 and changes(cast.A) == ["office_access_given"]
    counted = {
        row["afm"]: row["security_changes"]
        for row in api(secret).get("/api/office/clients/").json()["clients"]
    }
    assert counted == {AFM["A"]: 1, AFM["B"]: 1}  # at once, not at the next sweep
    shown = page(cast, "owner_a", "people/")
    [line] = shown.context["changes"]
    assert (line["what"], line["whom"], line["by"]) == (
        "Πρόσβαση μέλους του γραφείου",
        "Βοηθός γραφείου",
        "Από το γραφείο · " + cast.admin.email,
    )
    assert "@agent.invalid" not in shown.content.decode()  # the assistant by its name, as «Άνθρωποι» names it


def test_a_new_clients_office_access_is_told_to_nobody_and_shown_to_its_owner(cast):
    business, invitation, token = provision_business(
        cast.admin, cast.devices["admin"], "SYNTHETIC Delta", "094000009", world.unique_email("owner")
    )
    assert changes(business) == [
        "office_access_given",
        "office_access_given",
    ]  # the administrator and the clerk
    assert told(cast, business) == {}  # its owner is not there yet
    browser = Browser()
    assert browser.activate(invitation.id, token)[0].status_code == 200
    [texts] = told(cast, business).values()  # the owner's own activation alone
    assert len(texts) == 1 and texts[0][0].startswith("Η πρόσβασή σας στην επιχείρηση ενεργοποιήθηκε στις ")
    shown = browser.get(f"/b/{business.id}/people/").context["changes"]
    assert sorted(line["whom"] for line in shown if line["what"] == "Πρόσβαση μέλους του γραφείου") == sorted(
        [cast.admin.email, cast.clerk.email]
    )


# What the owner is sent stays theirs to open
# --------------------------------------------------------------------------


def test_an_owners_notice_waiting_is_not_sent_once_they_cannot_open_the_people_page(cast):
    helper = cast.members[("helper", "A")].id
    assert post(cast, "owner_a", f"people/{helper}/rights/", {"rights": ["documents"]}).status_code == 200
    set_rights(cast, "owner_a", sorted(set(world.ALL) - {"people"}))
    deliver(cast)
    assert notices(cast, "owner_a", "security:") == {"cancelled"}
    assert notices(cast, "helper", "security:") <= {"sent", "delivered"}


# Who it was: «Πρόσφατες αλλαγές» on the people page, and the office's «Αποστολές»
# ---------------------------------------


def test_the_people_page_names_the_person_each_notice_is_about(cast):
    assert post(cast, "owner_a", f"devices/{cast.devices['helper'].id}/revoke/").status_code == 200
    rep = cast.members[("rep", "A")].id
    assert post(cast, "admin", f"people/{rep}/rights/", {"rights": ["documents"]}).status_code == 200
    for who in ("owner_a", "admin"):  # those who open «Άνθρωποι & συσκευές», where the emails show
        shown = page(cast, who, "people/")
        assert [(line["what"], line["whom"], line["by"]) for line in shown.context["changes"]] == [
            ("Άλλαξε τι βλέπει", cast.people["rep"].email, "Από το γραφείο · " + cast.admin.email),
            ("Κλείδωμα συσκευής", cast.helper.email, "Από " + cast.owner_a.email),
        ]  # newest first
        html = shown.content.decode()
        assert "Πρόσφατες αλλαγές" in html and "Κλείδωμα συσκευής" in html and "Από το γραφείο · " in html
    later = timezone.now() + timedelta(days=8)
    with tenant_context(cast.A.id):  # no longer counted for the office after 7 days; shown for 30
        assert recent(later) == 0 and len(lines(now=later)) == 2
        assert lines(now=timezone.now() + timedelta(days=31)) == []


def test_every_change_of_the_30_days_is_shown_not_only_the_30_newest(cast):
    """The 31st change was dropped, and the person its notice sent the owner to look for with it."""
    from apps.audit.services import lock_audit_chain, record

    with tenant_context(cast.A.id):
        lock_audit_chain()
        for _ in range(31):
            record(
                "device.revoked",
                cast.devices["helper"].id,
                cast.owner_a,
                {"security": "device_locked", "person": str(cast.helper.pk)},
            )
        assert len(lines()) == 31


def test_the_offices_sendings_show_who_and_what_of_a_security_notice_to_administrators_only(cast):
    assert post(cast, "owner_a", f"devices/{cast.devices['helper'].id}/revoke/").status_code == 200
    html = page(cast, "clerk", "office/reminders/").content.decode()
    assert (
        "Ασφάλεια" in html
        and "Αλλαγή σε πρόσωπα ή συσκευές· τη βλέπουν ο ιδιοκτήτης και οι διαχειριστές του γραφείου." in html
    )
    assert "Κλειδώθηκε" not in html and cast.helper.email not in html and cast.owner_a.email not in html
    html = page(cast, "admin", "office/reminders/").content.decode()
    assert "Κλειδώθηκε μια συσκευή σας" in html and cast.helper.email in html
    set_rights(cast, "admin", ["messages", "documents", "tasks"])  # «Άνθρωποι» refuses them now
    html = page(cast, "admin", "office/reminders/").content.decode()
    assert "Κλειδώθηκε" not in html and cast.helper.email not in html


# The office's agent: how many, never what
# -----------------------------------------------------------------------------


def test_the_agent_reads_how_many_changes_each_client_had_in_the_last_7_days(cast):
    _item, secret = key(cast, ["clients:read"])  # the assistant given each client: one change at each
    assert [row["security_changes"] for row in api(secret).get("/api/office/clients/").json()["clients"]] == [
        1,
        1,
    ]
    helper = cast.members[("helper", "A")].id
    assert post(cast, "owner_a", f"people/{helper}/rights/", {"rights": ["documents"]}).status_code == 200
    assert post(cast, "owner_a", f"devices/{cast.devices['rep'].id}/revoke/").status_code == 200
    listed = api(secret).get("/api/office/clients/").json()["clients"]
    assert {row["afm"]: row["security_changes"] for row in listed} == {AFM["A"]: 3, AFM["B"]: 1}
    shown = api(secret).get(f"/api/office/clients/{AFM['A']}/").json()
    assert shown["security_changes"] == 3
    assert "Άλλαξε" not in str(shown) and cast.helper.email not in str(shown)  # how many, never what or who
    agent = connector(secret)
    clients, failed = call(agent, "list_clients")
    assert not failed and [row["security_changes"] for row in clients["clients"]] == [3, 1]
    status, failed = call(agent, "client_status", {"afm": AFM["A"]})
    assert not failed and status["security_changes"] == 3
    with tenant_context(cast.A.id):
        assert recent(timezone.now() + timedelta(days=6)) == 3
        assert recent(timezone.now() + timedelta(days=8)) == 0  # older than 7 days: no longer counted
    with tenant_context(cast.B.id):
        assert recent() == 1


def test_a_lock_sent_again_keeps_its_time_and_still_finishes_the_clients_a_restart_left(cast, monkeypatch):
    """The same lock sent again (its answer lost) wrote a new time and cleared the mark, so a
    client the restart left was never told. What is recorded later says the time of the lock itself."""
    from apps.accounts import services as accounts
    from apps.accounts.models import Device

    also_at_b(cast)
    device, person = cast.devices["owner_a"], cast.people["owner_a"]
    finish = accounts.recorded_elsewhere
    monkeypatch.setattr(
        accounts, "recorded_elsewhere", lambda device, **kw: None
    )  # the worker restarted here
    assert post(cast, "owner_a", f"devices/{device.id}/revoke/").status_code == 200
    locked = Device.objects.get(id=device.id).revoked_at - timedelta(
        hours=2
    )  # as if the lock was two hours ago
    Device.objects.filter(id=device.id).update(revoked_at=locked)
    with tenant_context(cast.A.id, person.pk):
        again = accounts.revoke_device(person, device.id)  # sent again, from another of their devices
    assert again and again.revoked_at == locked and again.unrecorded
    with tenant_context(cast.A.id):
        assert AuditEvent.objects.filter(event="device.revoked").count() == 1
    finish(again)
    assert changes(cast.B) == ["device_locked"] and not Device.objects.get(id=device.id).unrecorded
    [(theirs, _path)] = of(cast, "owner_b", cast.B)
    assert timezone.localtime(locked).strftime(" στις %d/%m/%Y %H:%M") in theirs, theirs
    with tenant_context(cast.B.id):
        assert [row["at"] for row in lines()] == [locked]


def test_a_lock_everywhere_tells_no_owner_who_had_already_removed_the_person(cast):
    """The removal left the device's access open, and a later lock everywhere told B's owner of a change to
    who opens B. The removal now ends that access with its time."""
    also_at_b(cast)
    with tenant_context(cast.B.id):
        member = Membership.objects.get(person=cast.owner_a)
    removed = post(
        cast, "owner_b", f"people/{member.id}/rights/", {"rights": [], "revoke": True}, business=cast.B
    )
    assert removed.status_code == 200, removed.content
    before = changes(cast.B)
    assert post(cast, "owner_a", f"devices/{cast.devices['owner_a'].id}/revoke/").status_code == 200
    assert changes(cast.B) == before and "device_locked" not in before


def test_a_lock_sent_again_keeps_its_time_and_its_one_record(cast):
    """The same lock, sent again after its answer was lost, wrote a new time."""
    from apps.accounts.models import Device

    device = cast.devices["helper"]
    assert post(cast, "owner_a", f"devices/{device.id}/revoke/").status_code == 200
    first = Device.objects.get(id=device.id).revoked_at
    assert post(cast, "owner_a", f"devices/{device.id}/revoke/").status_code == 200
    assert Device.objects.get(id=device.id).revoked_at == first
    with tenant_context(cast.A.id):
        assert AuditEvent.objects.filter(event="device.revoked", object_id=str(device.id)).count() == 1


def test_a_change_recorded_later_is_ordered_and_counted_by_when_it_happened(cast):
    """A lock recorded an hour late showed its own time but stood above a later change, and counted as recent
    by when it was recorded."""
    from apps.audit.services import lock_audit_chain
    from apps.notifications.security import recorded

    assert (
        post(cast, "owner_a", f"devices/{cast.devices['rep'].id}/revoke/").status_code == 200
    )  # a change now
    with tenant_context(cast.A.id):
        lock_audit_chain()
        recorded(
            "device.revoked",
            cast.devices["helper"].id,
            cast.helper,
            "device_locked",
            cast.helper,
            told=False,
            at=timezone.now() - timedelta(minutes=30),
        )
        rows = lines()
        assert (
            len(rows) == 2 and rows[0]["at"] > rows[1]["at"]
        )  # the late record stands below the change after it
        lock_audit_chain()
        recorded(
            "device.revoked",
            cast.devices["rep"].id,
            cast.people["rep"],
            "device_locked",
            cast.people["rep"],
            told=False,
            at=timezone.now() - timedelta(days=8),
        )
        assert recent() == len([row for row in lines() if row["at"] > timezone.now() - timedelta(days=7)])
        assert lines()[-1]["at"] < timezone.now() - timedelta(days=7)
