"""DEVICE-01..10 and DEVICE-12: activation by a one-time link, sign-in with the PIN chosen for the activated device and
only on it, sessions bound to it; on Windows the link activates the app."""

import re
import uuid
from datetime import timedelta
import pytest
from django.utils import timezone
from apps.accounts.models import Activation, Device, Invitation, Person, ChannelBinding
from apps.accounts.services import TERMS_VERSION
from apps.audit.models import AuditEvent
from apps.businesses.models import FirmStaff, Membership, OfficeAlert
from core.tenancy import tenant_context
from tests.support import world
from tests.support.ceremony import Browser, JSON, device_link, link_parts, new_pin
from tests.support.defects import given


def invite(cast, by="owner_a", business="A", email=None, role="helper", rights=("documents", "messages")):
    response = cast.client(by).post(
        cast.page(getattr(cast, business), "people/invite/"),
        {
            "email": email or world.unique_email("invitee"),
            "role": role,
            "rights": ",".join(rights),
            "seen": timezone.now().isoformat(),
        },
        headers=JSON,
    )
    assert response.status_code == 201, response.content
    return link_parts(response.json()["activation_url"])


def alerts(business, kind):
    with tenant_context(business.id):
        return list(OfficeAlert.objects.filter(kind=kind))


# The whole ceremony ---------------------------------------------------------------------------------------------


def test_a_link_activates_a_device_that_then_signs_in_again(cast):
    invitation_id, token = invite(cast)
    browser = Browser()
    response, pin = browser.activate(invitation_id, token)
    assert response.status_code == 200, response.content
    device = Device.objects.get(id=response.json()["device_id"])
    assert browser.cookie("device_key").startswith(str(device.id) + ".")
    assert browser.cookie("device_binding")
    assert browser.get(cast.page(cast.A), headers=JSON).status_code == 200
    invitation = Invitation.objects.get(id=invitation_id)
    assert invitation.used_at and invitation.device_id == device.id
    with tenant_context(cast.A.id):
        member = Membership.objects.get(person=device.person)
        assert (member.role, sorted(member.rights)) == ("helper", ["documents", "messages"])
        assert set(
            AuditEvent.objects.filter(object_id__in=[str(device.id), str(device.person_id)]).values_list(
                "event", flat=True
            )
        ) >= {"device.activated", "terms.accepted"}
    assert (
        device.person.terms_version == TERMS_VERSION
        and Person.objects.get(pk=device.person_id).terms_accepted_at
    )

    browser.forget_session()
    assert browser.get(cast.page(cast.A), headers=JSON).status_code == 401
    signed = browser.sign_in(pin)
    assert signed.status_code == 200, signed.content
    assert browser.get(cast.page(cast.A), headers=JSON).status_code == 200
    kept = Device.objects.get(id=device.id)
    assert kept.key_type == "pin" and kept.passcode_failures == 0
    assert (
        kept.passcode_hash and pin not in kept.passcode_hash
    )  # a digest tied to the device's key, never the PIN


def test_a_device_name_too_long_is_refused_whole_and_the_link_still_works(cast):
    invitation_id, token = invite(cast)
    browser = Browser()
    activation_id = browser.start(invitation_id, token).json()["activation_id"]
    refused = browser.register(
        activation_id, new_pin(), label="SYNTHETIC " * 13
    )  # the form allows 120 characters
    assert refused.status_code == 400 and refused.json()["error"] == "label_too_long"
    named = browser.register(activation_id, new_pin(), label="SYNTHETIC phone")
    assert named.status_code == 200, named.content
    assert Device.objects.get(id=named.json()["device_id"]).label == "SYNTHETIC phone"


@pytest.mark.parametrize(
    "pin,repeat,error",
    [
        ("12345", "12345", "pin_format"),
        ("1234567", "1234567", "pin_format"),
        ("12345a", "12345a", "pin_format"),
        ("123456\n", "123456\n", "pin_format"),
        ("\uff11\uff12\uff13\uff14\uff15\uff16", "\uff11\uff12\uff13\uff14\uff15\uff16", "pin_format"),
        (None, None, "pin_format"),
        (123456, 123456, "pin_format"),
        ("123456", "123465", "pin_mismatch"),
        ("123456", None, "pin_mismatch"),
    ],
    ids=[
        "five_digits",
        "seven_digits",
        "a_letter",
        "a_new_line",
        "other_digits",
        "none",
        "a_number",
        "typed_differently",
        "typed_once",
    ],
)
def test_the_pin_step_takes_six_digits_typed_twice_and_a_slip_leaves_the_link_usable(
    cast, pin, repeat, error
):
    invitation_id, token = invite(cast)
    browser = Browser()
    started = browser.start(invitation_id, token).json()
    assert started["known_device"] is False  # a new device: the page asks for the PIN
    refused = browser.post(
        "/auth/activation/pin/",
        {"activation_id": started["activation_id"], "pin": pin, "repeat": repeat, "label": "Synthetic phone"},
    )
    assert refused.status_code == 400 and refused.json()["error"] == error
    invitation = Invitation.objects.get(id=invitation_id)
    assert not invitation.used_at and not Device.objects.filter(person=invitation.person).exists()
    assert browser.register(started["activation_id"], new_pin()).status_code == 200


# DEVICE-01: the PIN opens only the device it was chosen on --------------------------------------------------------


def test_a_pin_does_not_sign_in_on_a_browser_that_was_never_activated(cast):
    invitation_id, token = invite(cast)
    first = Browser()
    _, pin = first.activate(invitation_id, token)
    elsewhere = Browser()
    response = elsewhere.sign_in(pin)
    assert response.status_code == 401 and response.json()["error"] == "device_not_approved"
    device_id = first.cookie("device_key").partition(".")[0]
    elsewhere.client.cookies["device_key"] = device_id + ".guessed-secret"
    assert elsewhere.sign_in(pin).status_code == 401
    # Tries without the device's key are not counted on it: nobody locks someone else's device from afar.
    assert Device.objects.get(id=device_id).passcode_failures == 0


def test_a_pin_opens_only_the_device_it_was_chosen_on(cast):
    invitation_id, token = invite(cast)
    Browser().activate(invitation_id, token, pin="408215")
    cast.people["newcomer"] = Invitation.objects.get(id=invitation_id).person
    second = Browser()
    response, _ = second.activate(*device_link(cast, "newcomer"), pin="730194")
    assert response.status_code == 200, response.content
    second.forget_session()
    # The second browser holds its own device key; the first device's PIN does not sign in through it.
    refused = second.sign_in("408215")
    assert refused.status_code == 401 and refused.json()["error"] == "wrong_pin"
    assert second.sign_in("730194").status_code == 200


def test_the_same_pin_on_two_devices_leaves_two_different_digests(cast):
    """What the server keeps of a PIN is tied to its device's key: a copy of the database cannot be tried against the
    million possible PINs."""
    invitation_id, token = invite(cast)
    first, _ = Browser().activate(invitation_id, token, pin="246802")
    cast.people["newcomer"] = Invitation.objects.get(id=invitation_id).person
    second, _ = Browser().activate(*device_link(cast, "newcomer"), pin="246802")
    one, two = (Device.objects.get(id=answer.json()["device_id"]) for answer in (first, second))
    assert one.passcode_hash != two.passcode_hash
    assert "246802" not in one.passcode_hash + two.passcode_hash


# DEVICE-02: a wrong PIN is counted on its device; the fifth in a row locks it until a new link ---------------------


def _signed_out(cast):
    """An activated device whose session is gone: the device key stays, the PIN is asked."""
    invitation_id, token = invite(cast)
    browser = Browser()
    response, pin = browser.activate(invitation_id, token)
    given(response.status_code == 200, "the device is activated")
    browser.forget_session()
    return browser, pin, Device.objects.get(id=response.json()["device_id"])


def wrong(pin):
    """Six digits that are not `pin`."""
    return f"{(int(pin) + 1) % 10**6:06d}"


def test_a_wrong_pin_says_how_many_tries_are_left_and_opens_nothing(cast):
    browser, pin, device = _signed_out(cast)
    response = browser.sign_in(wrong(pin))
    assert response.status_code == 401 and response.json()["error"] == "wrong_pin"
    assert response.json()["message"] == "Λάθος PIN. Μένουν 4 προσπάθειες πριν κλειδώσει η συσκευή."
    assert browser.get(cast.page(cast.A), headers=JSON).status_code == 401
    assert Device.objects.get(id=device.id).passcode_failures == 1


def test_a_pin_that_is_not_six_digits_costs_no_try(cast):
    browser, pin, device = _signed_out(cast)
    for typed in ("12345", "1234567", "abcdef", "", None, int(pin)):
        response = browser.sign_in(typed)
        assert response.status_code == 400 and response.json()["error"] == "pin_format", typed
    assert Device.objects.get(id=device.id).passcode_failures == 0
    assert browser.sign_in(pin).status_code == 200


def test_a_right_pin_starts_the_count_again(cast):
    browser, pin, device = _signed_out(cast)
    for _ in range(4):
        given(browser.sign_in(wrong(pin)).status_code == 401, "a wrong PIN")
    assert browser.sign_in(pin).status_code == 200
    assert Device.objects.get(id=device.id).passcode_failures == 0
    browser.forget_session()
    assert "Μένουν 4 προσπάθειες" in browser.sign_in(wrong(pin)).json()["message"]


def test_the_fifth_wrong_pin_in_a_row_locks_the_device_until_a_new_link(cast):
    browser, pin, device = _signed_out(cast)
    with tenant_context(cast.A.id):
        binding = ChannelBinding.objects.create(
            person=device.person,
            business_id=cast.A.id,
            channel="webpush",
            address_enc=b"x",
            address_hash="p" * 64,
            device=device,
        )
    cast.people["locked"] = device.person
    waiting = device_link(cast, "locked")  # a link not used yet, in the mail of the phone being tried
    answers = [browser.sign_in(wrong(pin)).json() for _ in range(4)]
    assert [answer["error"] for answer in answers] == ["wrong_pin"] * 4
    assert answers[-1]["message"] == "Λάθος PIN. Μένει 1 προσπάθεια πριν κλειδώσει η συσκευή."
    locked = browser.sign_in(wrong(pin))
    assert locked.status_code == 401 and locked.json()["error"] == "device_locked_pin"
    assert "νέο σύνδεσμο" in locked.json()["message"]
    assert Device.objects.get(id=device.id).revoked_at
    assert ChannelBinding.objects.get(id=binding.id).revoked_at  # its push link goes with it
    assert browser.sign_in(pin).json()["error"] == "device_not_approved"  # the right PIN, too late
    with tenant_context(cast.A.id):
        event = AuditEvent.objects.get(event="device.revoked", object_id=str(device.id))
    assert (event.metadata["security"], event.metadata["by"]) == ("device_locked", "pin")
    # As at every lock, the person's links not used yet are cancelled; the office's new one activates again.
    assert Invitation.objects.get(id=waiting[0]).revoked_at
    assert browser.activate(*waiting)[0].status_code == 400
    again, new = browser.activate(*device_link(cast, "locked"))
    assert again.status_code == 200, again.content
    browser.forget_session()
    assert browser.sign_in(new).status_code == 200


def test_the_persons_own_signed_in_device_adds_a_business_without_a_new_pin(cast):
    """A link for another business opened on the person's device, signed in, adds the business to that device;
    the page asks for no PIN (known_device) and the device keeps the one it has."""
    email = world.unique_email("known-device")
    first_id, first_token = invite(cast, by="admin", email=email)  # the office's link: its key may open B too
    browser = Browser()
    response, pin = browser.activate(first_id, first_token)
    given(response.status_code == 200, "the browser serves business A")
    second_id, second_token = invite(cast, by="admin", business="B", email=email)
    started = browser.start(second_id, second_token)
    assert started.status_code == 200 and started.json()["known_device"] is True
    added = browser.post(
        "/auth/activation/pin/", {"activation_id": started.json()["activation_id"], "label": "Synthetic"}
    )
    assert added.status_code == 200 and added.json()["device_id"] == response.json()["device_id"]
    browser.forget_session()
    assert browser.sign_in(pin).status_code == 200
    assert browser.get(cast.page(cast.B), headers=JSON).status_code == 200


def _pin_from_another_browser(cast):
    invitation_id, token = invite(cast)
    browser = Browser()
    activation_id = browser.start(invitation_id, token).json()["activation_id"]
    thief = Browser()
    return invitation_id, activation_id, browser, thief.register(activation_id, new_pin())


def test_the_pin_step_belongs_to_the_browser_that_opened_the_link(cast):
    invitation_id, activation_id, browser, response = _pin_from_another_browser(cast)
    assert response.status_code == 400 and response.json()["error"] == "activation_not_verified"
    invitation = Invitation.objects.get(id=invitation_id)
    assert not invitation.used_at and not Device.objects.filter(person=invitation.person).exists()
    assert browser.register(activation_id, new_pin()).status_code == 200  # its own browser carries on


def test_malformed_ceremony_input_is_refused_without_detail(cast):
    browser = Browser()
    refused = browser.post("/auth/activation/pin/", {"activation_id": "not-a-uuid", "pin": "135790"})
    assert refused.status_code == 400 and refused.json()["error"] == "activation_not_verified"
    assert browser.post("/auth/activation/pin/", {}).json() == {"error": "invalid_auth_request"}
    assert browser.post("/auth/login/", {}).json()["error"] == "pin_format"
    response = browser.client.post("/auth/activation/start/", data="[1,2]", content_type="application/json")
    assert response.status_code == 400
    response = browser.client.post("/auth/login/", data="[1,2]", content_type="application/json")
    assert response.status_code == 400


# DEVICE-03: a business session needs the live device, its binding and fresh proof --------------------------------


def test_a_session_without_its_binding_cookie_opens_nothing(cast):
    client = cast.client("owner_a")
    del client.cookies["device_binding"]
    response = client.get(cast.page(cast.A), headers=JSON)
    assert response.status_code == 401 and response.json()["error"] == "device_binding_failed"
    page = client.get(cast.page(cast.A, "documents/"))
    assert page.status_code == 302 and page["Location"].startswith("/?next=")


def test_in_production_the_csrf_and_binding_cookies_belong_to_this_host_alone():
    """Other apps live on sibling subdomains of the same domain, and could plant a csrftoken or a
    device_binding cookie for it. In production both carry __Host- (Secure, Path=/, no Domain), as the session does."""
    import os
    import secrets
    import subprocess
    import sys
    from django.conf import settings

    env = {
        **os.environ,
        "TECHMERION_MODE": "production",
        "PUBLIC_ORIGIN": "https://portal.example.test",
        "DJANGO_SETTINGS_MODULE": "config.settings",
        "DJANGO_SECRET_KEY": "synthetic-" + secrets.token_hex(24),
        "PGHOST": "/var/run/postgresql",
        "PRIVATE_STORAGE": "s3",
        "S3_BUCKET": "synthetic",
        "S3_ENDPOINT": "https://s3.synthetic.test",
        "S3_REGION": "synthetic",
        "CLAMAV_HOST": "clamav",
        "EMAIL_BACKEND": "django.core.mail.backends.smtp.EmailBackend",
        "EMAIL_HOST": "relay.synthetic.test",
        "DEFAULT_FROM_EMAIL": "Techmerion <no-reply@synthetic.test>",
        "WEBPUSH_PRIVATE_KEY": "",
        "TRUSTED_PROXY_NETWORKS": "10.0.0.1/32",
        "OFFICE_LEGAL_NAME": "SYNTHETIC ΛΟΓΙΣΤΙΚΗ Ε.Ε.",
        "OFFICE_ADDRESS": "SYNTHETIC 1, Αθήνα",
        "OFFICE_AFM": "094000001",
        "OFFICE_EMAIL": "office@synthetic.test",
        "OFFICE_HOSTING": "SYNTHETIC host, Ελλάδα",
        "OFFICE_EMAIL_PROVIDER": "SYNTHETIC mail, ΕΕ",
        "DEPLOYMENT_REVIEWED": "true",
    }
    shown = (
        "import django; django.setup(); from django.conf import settings as s; print(s.CSRF_COOKIE_NAME, "
        "s.DEVICE_BINDING_COOKIE, s.CSRF_COOKIE_SECURE, s.CSRF_COOKIE_PATH, s.CSRF_COOKIE_DOMAIN)"
    )
    run = subprocess.run(
        [sys.executable, "-c", shown],
        cwd=settings.BASE_DIR,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert run.stdout.split() == ["__Host-csrftoken", "__Host-device_binding", "True", "/", "None"], (
        run.stderr[-400:]
    )


def test_a_binding_cookie_under_its_old_name_is_read_once_and_moved(cast, settings):
    """A device activated before the __Host- name keeps working; its cookie moves to the new name."""
    settings.DEVICE_BINDING_COOKIE = "__Host-device_binding"
    settings.SESSION_COOKIE_SECURE = True  # as in production
    client = cast.client("owner_a")  # its binding under the old name, device_binding
    first = client.get(cast.page(cast.A), headers=JSON)
    assert first.status_code == 200, first.content
    moved, old = first.cookies["__Host-device_binding"], first.cookies["device_binding"]
    assert (
        moved.value and moved["secure"] and moved["httponly"] and moved["path"] == "/" and not moved["domain"]
    )
    assert old["max-age"] == 0 and not old.value
    del client.cookies["device_binding"]
    second = client.get(cast.page(cast.A), headers=JSON)
    assert second.status_code == 200 and "__Host-device_binding" not in second.cookies
    client.cookies["__Host-device_binding"] = "copied-from-elsewhere"
    assert client.get(cast.page(cast.A), headers=JSON).status_code == 401


def test_the_move_keeps_a_binding_the_view_set_itself(settings):
    """An activation that began under the old name and turned the session round set a fresh binding,
    and the move wrote the old one over it: the next page refused the device."""
    from types import SimpleNamespace
    from django.http import JsonResponse
    from core.http import set_device_binding
    from core.middleware import DeviceBindingMove

    settings.DEVICE_BINDING_COOKIE = "__Host-device_binding"

    def view(request):
        response = JsonResponse({})
        set_device_binding(response, "fresh")
        return response

    response = DeviceBindingMove(view)(SimpleNamespace(moved_device_binding="old"))
    assert response.cookies["__Host-device_binding"].value == "fresh"
    assert response.cookies["device_binding"]["max-age"] == 0


def test_a_wrong_binding_cookie_opens_nothing(cast):
    client = cast.client("owner_a")
    client.cookies["device_binding"] = "copied-from-elsewhere"
    assert client.get(cast.page(cast.A), headers=JSON).status_code == 401


def test_a_copied_session_cookie_without_the_binding_opens_nothing(cast):
    from django.test import Client

    original = cast.client("owner_a")
    copy = Client(REMOTE_ADDR=world.random_ip())
    copy.cookies["techmerion_session"] = original.cookies["techmerion_session"].value
    assert copy.get(cast.page(cast.A), headers=JSON).status_code == 401


def test_a_revoked_device_ends_its_sessions(cast):
    client = cast.client("owner_a")
    Device.objects.filter(id=cast.devices["owner_a"].id).update(revoked_at=timezone.now())
    response = client.get(cast.page(cast.A), headers=JSON)
    assert response.status_code == 401 and response.json()["error"] == "device_revoked"
    assert (
        client.get(cast.page(cast.A), headers=JSON).json()["error"] == "login_required"
    )  # the session was flushed


def test_device_proof_expires_after_twelve_hours(cast):
    stale = timezone.now() - timedelta(hours=12, seconds=5)
    client = world.browser(cast.owner_a, cast.devices["owner_a"], proved_at=stale)
    response = client.get(cast.page(cast.A), headers=JSON)
    assert response.status_code == 401 and response.json()["error"] == "device_session_expired"
    fresh = world.browser(
        cast.owner_a, cast.devices["owner_a"], proved_at=timezone.now() - timedelta(hours=11)
    )
    assert fresh.get(cast.page(cast.A), headers=JSON).status_code == 200


def test_an_account_login_without_a_device_opens_nothing(cast):
    from django.test import Client

    client = Client(REMOTE_ADDR=world.random_ip())
    client.force_login(cast.owner_a, backend="django.contrib.auth.backends.ModelBackend")
    response = client.get(cast.page(cast.A), headers=JSON)
    assert response.status_code == 401 and response.json()["error"] == "device_activation_required"


def test_a_session_for_one_persons_device_does_not_serve_another_person(cast):
    client = world.browser(cast.owner_a, cast.devices["rep"])
    assert client.get(cast.page(cast.A), headers=JSON).status_code == 401


def test_an_inactive_person_is_signed_out(cast):
    client = cast.client("owner_a")
    Person.objects.filter(pk=cast.owner_a.pk).update(is_active=False)
    assert client.get(cast.page(cast.A), headers=JSON).json()["error"] == "login_required"


def test_a_person_removed_from_this_business_gets_a_page_not_a_loop(cast):
    with tenant_context(cast.A.id):
        Membership.objects.filter(person=cast.owner_a).update(active=False)
    client = cast.client("owner_a")
    assert client.get(cast.page(cast.A), headers=JSON).status_code == 404
    assert client.get(cast.page(cast.A)).status_code == 404  # not sent to sign in again, which would loop


def test_logout_ends_the_session_and_clears_the_cache(cast):
    client = cast.client("owner_a")
    kept = {
        name: morsel.value for name, morsel in client.cookies.items()
    }  # what a copied cookie jar still holds
    response = client.post("/auth/logout/", headers=JSON)
    assert response.status_code == 200 and response["Clear-Site-Data"] == '"cache"'
    assert response.json()["message"] == "Αποσυνδεθήκατε."  # the page said "Αποθηκεύτηκε." (pages-15)
    assert client.get(cast.page(cast.A), headers=JSON).status_code == 401
    # The old cookies sent again, the device binding among them, open nothing.
    from django.test import Client

    replay = Client()
    for name, value in kept.items():
        replay.cookies[name] = value
    assert replay.get(cast.page(cast.A), headers=JSON).status_code == 401
    assert replay.get(cast.page(cast.A, "messages/"), headers=JSON).status_code == 401


# DEVICE-04: cookie-authenticated changes need the CSRF token -----------------------------------------------------


def test_a_cross_site_post_without_the_csrf_token_is_refused(cast):
    client = cast.client("owner_a", csrf=True)
    response = client.post(cast.page(cast.A, "messages/send/"), {"body": "hello"}, headers=JSON)
    assert response.status_code == 403
    client.get("/")  # the page sets the CSRF cookie
    token = client.cookies["csrftoken"].value
    response = client.post(
        cast.page(cast.A, "messages/send/"), {"body": "hello"}, headers={**JSON, "x-csrftoken": token}
    )
    assert response.status_code == 201


def test_a_form_the_browser_posts_itself_passes_the_csrf_check(cast):
    """The terms and the bank pack are plain forms: the browser posts them, not app.js. Under `Referrer-Policy:
    no-referrer` a browser sends such a post with `Origin: null`, which the CSRF check refuses, so nobody could accept
    new terms. The policy is same-origin: this site gets its own Origin, others nothing."""
    Person.objects.filter(pk=cast.owner_a.pk).update(terms_version="2020-01-01")
    client = cast.client("owner_a", csrf=True)
    page = client.get("/terms/?next=/")
    assert page["Referrer-Policy"] == "same-origin"
    assert page.content.count(b'method="post" action="/terms/accept/"') == 2  # posted by the browser itself
    token = client.cookies["csrftoken"].value
    form = {"version": TERMS_VERSION, "next": "/", "csrfmiddlewaretoken": token}
    # What a browser sent under the old policy, and what a page of unknown origin still sends: refused.
    refused = client.post("/terms/accept/", form, headers={"Origin": "null"})
    assert refused.status_code == 403
    assert Person.objects.get(pk=cast.owner_a.pk).terms_version == "2020-01-01"
    accepted = client.post("/terms/accept/", form, headers={"Origin": "http://testserver"})
    assert accepted.status_code == 302 and accepted["Location"] == "/"
    assert Person.objects.get(pk=cast.owner_a.pk).terms_version == TERMS_VERSION


def test_a_refused_form_says_so_in_words_and_leads_back(cast):
    """Django's own answer to a refused form is a bare page, "CSRF verification failed". The app's forms get JSON with words to show; a form the browser posted itself gets a page with a way back
    to the page it was on, and never to another site. Nothing says why it was refused."""
    Person.objects.filter(pk=cast.owner_a.pk).update(terms_version="2020-01-01")
    client = cast.client("owner_a", csrf=True)
    client.get("/terms/?next=/")
    form = {"version": TERMS_VERSION, "next": "/", "csrfmiddlewaretoken": "not-the-token"}
    page = client.post(
        "/terms/accept/", form, headers={"Accept": "text/html", "Referer": "http://testserver/terms/?next=/"}
    )
    text = page.content.decode()
    assert page.status_code == 403 and "text/html" in page["Content-Type"]
    assert "Το αίτημα δεν έγινε δεκτό" in text and 'href="/terms/"' in text
    assert "CSRF" not in text and "verification" not in text
    for elsewhere in (
        "https://evil.example/terms/",
        "http://testserver.evil.example/x",
        "javascript:alert(1)",
        "http://testserver/\\evil.example/",  # a browser reads the backslash as a slash
        "",
    ):
        page = client.post("/terms/accept/", form, headers={"Accept": "text/html", "Referer": elsewhere})
        text = page.content.decode()
        assert page.status_code == 403 and "evil" not in text and "alert(1)" not in text
        assert 'href="/terms/"' not in text and 'class="button secondary" href="/"' in text
    asked = client.post(cast.page(cast.A, "messages/send/"), {"body": "hello"}, headers=JSON)
    assert asked.status_code == 403 and asked.json()["error"] == "csrf_refused" and asked.json()["message"]
    assert Person.objects.get(pk=cast.owner_a.pk).terms_version == "2020-01-01"


def test_every_form_the_browser_posts_itself_is_known():
    """Nearly every form goes through static/app.js (`data-async`, or a submit handler that sends it), which carries
    the site's origin and shows a refusal's words. A form the browser posts itself does neither, and no test here can
    press it as a browser does: the terms button answered 403 on the live server for five hours. So the
    list is closed. A new plain form is pressed once in a real browser on a deployed copy, then added here."""
    import re
    from pathlib import Path

    plain = set()
    for template in sorted(Path("templates").glob("*.html")):
        for tag in re.findall(r"<form\b[^>]*>", template.read_text(encoding="utf-8")):
            if re.search(r'method="post"', tag, re.I) and "data-async" not in tag:
                action = re.search(r'action="([^"]*)"', tag).group(1)
                plain.add((template.name, re.sub(r"\{\{[^}]*\}\}", "<id>", action)))
    assert plain == {
        ("terms.html", "/terms/accept/"),
        ("bank.html", "/b/<id>/documents/bank-pack/"),
        ("documents.html", "/b/<id>/documents/bank-pack/"),
        (
            "office_compose.html",
            "/office/send/",
        ),  # sent by its own handler in static/app.js, never by the browser
        # The two PIN forms are sent by static/auth.js. They say "post" only so that a press before the script has
        # loaded cannot put the PIN in the address (history, logs): that press shows the same page again.
        ("login.html", "/"),
        ("activation.html", "/activate/<id>/"),
    }


def test_the_pin_forms_carry_the_csrf_token(cast):
    """The build's scan (ZAP, rule 10202) fails on a form that posts without Django's token. Every POST form on
    the login and activation pages (including #activation-form) must carry it, and scripts load through {% static
    %}."""
    import re
    import uuid
    from pathlib import Path
    from django.test import Client

    for path in ("/", f"/activate/{uuid.uuid4()}/"):
        page = Client().get(path).content.decode()
        forms = re.findall(r'<form\b[^>]*method="post"[^>]*>.*?</form>', page, re.I | re.S)
        assert forms, path
        for form in forms:
            assert 'name="csrfmiddlewaretoken"' in form, (path, form[:120])
    for name in ("login.html", "activation.html", "reader.html"):
        raw = (Path("templates") / name).read_text(encoding="utf-8")
        assert 'src="/static/' not in raw, name


def test_an_obvious_pin_is_refused_when_chosen_and_spends_nothing(cast):
    """With five tries, 123456 and 111111 are what a finder of the device tries first."""
    from apps.accounts.services import obvious_pin

    for pin in ("123456", "654321", "111111", "000000", "123123", "121212", "890123"):
        assert obvious_pin(pin), pin
    for pin in ("408215", "730194", "482915"):
        assert not obvious_pin(pin), pin
    invitation_id, token = invite(cast, email=world.unique_email("obvious"))
    browser = Browser()
    started = browser.start(invitation_id, token)
    given(started.status_code == 200, "the link opens")
    refused = browser.register(started.json()["activation_id"], "123456")
    assert refused.status_code == 400 and refused.json()["error"] == "pin_obvious"
    assert Invitation.objects.get(id=invitation_id).used_at is None
    assert (
        browser.register(started.json()["activation_id"], "408215").status_code == 200
    )  # the same activation


def test_the_pin_is_kept_as_djangos_own_password_record(cast, settings):
    """The record is made by Django's hasher (scrypt in production: the first of PASSWORD_HASHERS), salted, over the
    digest that ties the PIN to the device's secret; it opens with that secret and PIN and with nothing else."""
    from django.conf import global_settings
    from apps.accounts.services import pin_matches, pin_record
    import config.settings as shipped

    assert shipped.PASSWORD_HASHERS[0] == "django.contrib.auth.hashers.ScryptPasswordHasher"
    assert shipped.PASSWORD_HASHERS[0] in global_settings.PASSWORD_HASHERS
    settings.PASSWORD_HASHERS = shipped.PASSWORD_HASHERS
    one, two = pin_record("secret-a", "408215"), pin_record("secret-a", "408215")
    assert one.startswith("scrypt$") and one != two and len(one) <= 255 and "408215" not in one
    assert pin_matches(one, "secret-a", "408215")
    assert not pin_matches(one, "secret-a", "408216") and not pin_matches(one, "secret-b", "408215")
    assert not pin_matches("", "secret-a", "408215") and not pin_matches("not-a-record", "secret-a", "408215")


def test_a_link_older_than_a_five_pin_lock_activates_nothing_even_if_its_cancelling_failed(cast, monkeypatch):
    """The fifth wrong PIN locks the device in one transaction and cancels the person's links in the next.
    A failure between the two left an older link able to make a new device. The lock itself now ends such a link;
    a link the office gives after the lock works."""
    from apps.accounts import services

    email = world.unique_email("five-then-old-link")
    first_id, first_token = invite(cast, by="admin", email=email)
    browser = Browser()
    response, pin = browser.activate(first_id, first_token)
    given(response.status_code == 200, "the first device")
    person = Device.objects.get(id=response.json()["device_id"]).person
    cast.people["five"] = person
    old_id, old_token = device_link(cast, "five")  # waiting in the mail when the PINs are tried
    browser.forget_session()
    wrong = "408215" if pin != "408215" else "730194"
    for _ in range(4):
        given(browser.sign_in(wrong).status_code == 401, "a wrong PIN")

    def broken(*args, **kwargs):
        raise RuntimeError("the cancelling failed")

    monkeypatch.setattr(services, "cancel_enrolling", broken)
    given(browser.sign_in(wrong).status_code == 400, "the fifth: locked, then the cancelling fails")
    monkeypatch.undo()
    given(Device.objects.get(id=response.json()["device_id"]).revoked_at is not None, "the fifth locked it")
    given(Invitation.objects.get(id=old_id).revoked_at is None, "the old link was left uncancelled")
    refused, _ = Browser().activate(old_id, old_token)
    assert refused.status_code == 409 and refused.json()["error"] == "invitation_revoked"
    assert Device.objects.filter(person=person, revoked_at__isnull=True).count() == 0
    fresh, _ = Browser().activate(*device_link(cast, "five"))
    assert fresh.status_code == 200, fresh.content


def test_a_link_the_office_gives_right_after_a_five_pin_lock_survives_the_locks_own_cancelling(
    cast, monkeypatch
):
    """The lock commits, then a second transaction cancels the person's links. A
    way back the office gave between the two was cancelled with the old ones. Only links given up to the lock end."""
    from apps.accounts import services

    email = world.unique_email("five-then-new-link")
    first_id, first_token = invite(cast, by="admin", email=email)
    browser = Browser()
    response, pin = browser.activate(first_id, first_token)
    given(response.status_code == 200, "the first device")
    person = Device.objects.get(id=response.json()["device_id"]).person
    cast.people["five-new"] = person
    old_id, old_token = device_link(cast, "five-new")  # waiting in the mail when the PINs are tried
    browser.forget_session()
    wrong = "408215" if pin != "408215" else "730194"
    for _ in range(4):
        given(browser.sign_in(wrong).status_code == 401, "a wrong PIN")
    cancel, given_meanwhile = services.cancel_enrolling, []

    def after_the_office_acted(*args, **kwargs):  # the lock is committed; the office gives the way back first
        given_meanwhile.append(device_link(cast, "five-new"))
        return cancel(*args, **kwargs)

    monkeypatch.setattr(services, "cancel_enrolling", after_the_office_acted)
    locked = browser.sign_in(wrong)
    monkeypatch.undo()
    assert locked.status_code == 401 and locked.json()["error"] == "device_locked_pin"
    [(new_id, new_token)] = given_meanwhile
    assert Invitation.objects.get(id=old_id).revoked_at is not None  # the link from before the lock ended
    assert Invitation.objects.get(id=new_id).revoked_at is None
    refused, _ = Browser().activate(old_id, old_token)
    assert refused.status_code == 400 and refused.json()["error"] == "invalid_invitation"
    fresh, _ = Browser().activate(new_id, new_token)
    assert fresh.status_code == 200, fresh.content
    assert Device.objects.filter(person=person, revoked_at__isnull=True).count() == 1


def test_only_bearer_service_routes_are_exempt_from_csrf():
    from django.urls import get_resolver

    exempt = []
    for pattern in get_resolver().url_patterns:
        view = pattern.callback
        if getattr(view, "csrf_exempt", False):
            exempt.append(pattern.name)
            assert getattr(view, "service_endpoint", None), pattern.name
    assert set(exempt) == {
        "import_api",
        "figures_api",
        "obligations_api",
        "worker_claim",
        "worker_heartbeat",
        "worker_input",
        "worker_result",
        "worker_media",
        "worker_fail",
        "archive_list",
        "archive_item",
        "archive_bytes",
        "archive_ack",  # the office archive
        # the office's API, by its keys only (core/office_api.py)
        "office_api_key",
        "office_api_clients",
        "office_api_client",
        "office_api_requests_read",
        "office_api_messages_read",
        "office_api_files",
        "office_api_file",
        "office_api_figures",
        "office_api_figures_period",
        "office_api_obligations",
        "office_api_messages",
        "office_api_requests",
        "office_api_requests_close",
        "office_api_activity",
        "office_api_security",
    }


def test_the_ceremony_posts_need_the_csrf_token(cast):
    browser = Browser(csrf=True)
    response = browser.client.post("/auth/login/", data="{}", content_type="application/json")
    assert response.status_code == 403
    response = browser.client.post("/auth/activation/start/", data="{}", content_type="application/json")
    assert response.status_code == 403


# DEVICE-05: new devices come from the office; an activation stays in its browser ---------------------------------


def test_a_client_cannot_issue_a_device_link_only_ask_the_office(cast):
    response = cast.client("owner_a").post(
        cast.page(cast.A, "people/extra-device/"), {"person_id": cast.owner_a.pk}, headers=JSON
    )
    assert response.status_code == 202 and "activation_url" not in response.json()
    assert [a.subject_kind for a in alerts(cast.A, "device_request")] == ["membership"]
    assert not Invitation.objects.filter(person=cast.owner_a, used_at__isnull=True).exists()


def test_another_browser_cannot_take_over_a_started_activation(cast):
    invitation_id, token = invite(cast)
    first = Browser()
    started = first.start(invitation_id, token).json()["activation_id"]
    second = Browser()
    assert second.start(invitation_id, token).status_code in (400, 409)
    again = first.start(invitation_id, token)  # a reload in the same browser carries on
    assert again.status_code == 200 and again.json()["activation_id"] == started
    assert Activation.objects.filter(invitation_id=invitation_id).count() == 1


def test_a_second_browser_with_a_session_is_told_the_activation_already_started(cast):
    invitation_id, token = invite(cast)
    Browser().start(invitation_id, token)
    second = Browser()
    assert second.start(*invite(cast)).status_code == 200  # an earlier step that left this browser a session
    response = second.start(invitation_id, token)
    assert response.status_code == 409 and response.json()["error"] == "activation_already_started"


def test_a_second_browser_is_told_the_activation_already_started(cast):
    invitation_id, token = invite(cast)
    Browser().start(invitation_id, token)
    response = Browser().start(invitation_id, token)
    assert response.status_code == 409 and response.json()["error"] == "activation_already_started"


def test_ending_a_membership_cancels_its_pending_device_link(cast):
    invitation_id, token = device_link(cast, "rep")
    browser = Browser()
    activation_id = browser.start(invitation_id, token).json()["activation_id"]
    member = cast.members[("rep", "A")]
    response = cast.client("owner_a").post(
        cast.page(cast.A, f"people/{member.id}/rights/"),
        {"rights": "documents", "revoke": "true"},
        headers=JSON,
    )
    assert response.status_code == 200
    refused = browser.register(activation_id, new_pin())
    assert refused.json()["error"] == "activation_not_verified"
    assert Invitation.objects.get(id=invitation_id).revoked_at


def test_an_older_link_does_not_bring_back_a_revoked_membership(cast):
    invitation_id, token = device_link(cast, "rep")
    browser = Browser()
    started = browser.start(invitation_id, token).json()["activation_id"]
    with tenant_context(cast.A.id):  # revoked without touching the link (the second guard)
        Membership.objects.filter(person=cast.rep).update(
            active=False, updated_at=timezone.now() + timedelta(seconds=1)
        )
    response = browser.register(started, new_pin())
    assert response.status_code == 409 and response.json()["error"] == "membership_revoked"
    with tenant_context(cast.A.id):
        assert not Membership.objects.get(person=cast.rep).active


def test_an_extra_device_link_adds_the_device_and_keeps_the_membership_as_it_is_now(cast):
    """A link issued before the office changed the member's rights was refused; and it must never carry
    rights of its own into the membership either."""
    invitation_id, token = device_link(cast, "rep")
    member = cast.members[("rep", "A")]
    changed = cast.client("owner_a").post(
        cast.page(cast.A, f"people/{member.id}/rights/"), {"rights": "documents"}, headers=JSON
    )
    given(changed.status_code == 200, "the rights changed after the link was issued")
    Invitation.objects.filter(id=invitation_id).update(rights=world.ALL)  # and a link that asks for more
    response, _ = Browser().activate(invitation_id, token)
    assert response.status_code == 200
    with tenant_context(cast.A.id):
        kept = Membership.objects.get(person=cast.rep)
    assert kept.active and kept.role == member.role and kept.rights == ["documents"]


def test_a_link_from_another_business_on_an_activated_browser_keeps_its_first_business(cast):
    email = world.unique_email("two-businesses")
    first_id, first_token = invite(cast, email=email)
    browser = Browser()
    given(browser.activate(first_id, first_token)[0].status_code == 200, "the browser serves business A")
    second_id, second_token = invite(cast, by="admin", business="B", email=email)
    second = browser.activate(second_id, second_token)[0]
    given(second.status_code == 200, second.content)
    assert browser.get(cast.page(cast.B), headers=JSON).status_code == 200
    assert browser.get(cast.page(cast.A), headers=JSON).status_code == 200


def test_a_link_for_another_person_on_a_browser_that_holds_a_device_is_refused_and_keeps_both(cast):
    first_id, first_token = invite(cast, email=world.unique_email("holder"))
    browser = Browser()
    response, _ = browser.activate(first_id, first_token)
    given(response.status_code == 200, "the browser is the first person's device")
    held = browser.cookie("device_key")
    second_id, second_token = invite(cast, email=world.unique_email("second"))
    refused = browser.start(second_id, second_token)
    assert refused.status_code == 409 and refused.json()["error"] == "browser_held_by_another_person"
    assert Invitation.objects.get(id=second_id).used_at is None and browser.cookie("device_key") == held


def test_a_link_on_a_signed_out_browser_makes_a_new_device_in_place_of_the_held_one(cast):
    """A forgotten PIN is answered by a new link from the office. Signed out, the browser that holds the
    person's device gets a new device and PIN from the link; the held one is locked, not left counted (id-1)."""
    email = world.unique_email("signed-out")
    first_id, first_token = invite(cast, by="admin", email=email)  # the office's link: its key may open B too
    browser = Browser()
    response, pin = browser.activate(first_id, first_token)
    given(response.status_code == 200, "the browser serves business A")
    first_device, first_key = response.json()["device_id"], browser.cookie("device_key")
    browser.forget_session()  # twelve hours on, or the browser was closed
    second_id, second_token = invite(cast, by="admin", business="B", email=email)
    finished, second_pin = browser.activate(second_id, second_token)
    assert finished.status_code == 200, finished.content
    second_device = finished.json()["device_id"]
    assert second_device != first_device and browser.cookie("device_key").startswith(second_device + ".")
    assert Device.objects.get(id=first_device).revoked_at is not None  # locked in its place
    assert Device.objects.filter(person__email=email, revoked_at__isnull=True).count() == 1
    for business in (cast.A, cast.B):
        assert browser.get(cast.page(business), headers=JSON).status_code == 200
    browser.forget_session()
    assert browser.sign_in(second_pin).status_code == 200
    old = Browser()  # a copy of the old key, with the old PIN: locked
    old.client.cookies["device_key"] = first_key
    assert old.sign_in(pin).status_code == 401


def test_a_forgotten_pin_at_the_device_limit_is_answered_by_an_ordinary_link(cast):
    """The person has two devices and forgot the PIN of one: the office's ordinary link, opened on that one, replaces
    it alone. The other device keeps working, and there are still two."""
    email = world.unique_email("forgot")
    first_id, first_token = invite(cast, by="admin", email=email)
    forgetful, other = Browser(), Browser()
    response, first_pin = forgetful.activate(first_id, first_token)
    given(response.status_code == 200, "the first device")
    person = Device.objects.get(id=response.json()["device_id"]).person
    cast.people["forgot"] = person
    response, other_pin = other.activate(*device_link(cast, "forgot"))
    given(response.status_code == 200, "the second device")
    forgetful.forget_session()
    wrong = "000000" if first_pin != "000000" else "111111"
    given(forgetful.sign_in(wrong).status_code == 401, "a wrong PIN")
    finished, _ = forgetful.activate(*device_link(cast, "forgot"))
    assert finished.status_code == 200, finished.content
    assert Device.objects.filter(person=person, revoked_at__isnull=True).count() == 2
    assert forgetful.get(cast.page(cast.A), headers=JSON).status_code == 200
    other.forget_session()
    assert other.sign_in(other_pin).status_code == 200  # untouched by the link


def test_a_first_activation_whose_last_answer_is_lost_starts_again_from_its_link(cast):
    """The device was made and the answer that carried its key never arrived. The link,
    opened again, makes a new device; the one never used is locked, as nobody holds its key."""
    import copy

    email = world.unique_email("lost-answer")
    invitation_id, token = invite(cast, email=email)
    browser = Browser()
    started = browser.start(invitation_id, token)
    given(started.status_code == 200, "the link opens")
    before = copy.deepcopy(browser.client.cookies)
    finished = browser.register(started.json()["activation_id"], new_pin())
    assert finished.status_code == 200, finished.content
    browser.client.cookies = before  # the last answer lost: none of its cookies arrived
    again, _ = browser.activate(invitation_id, token)  # a new PIN, for the new device
    assert again.status_code == 200, again.content
    assert again.json()["device_id"] != finished.json()["device_id"]
    assert Device.objects.get(id=finished.json()["device_id"]).revoked_at
    assert Device.objects.filter(person__email=email, revoked_at__isnull=True).count() == 1
    assert browser.get(cast.page(cast.A), headers=JSON).status_code == 200
    assert (
        Browser().start(invitation_id, token).json()["error"] == "invitation_already_used"
    )  # used now: spent


def test_a_lock_between_the_link_and_its_last_step_cancels_the_link(cast):
    """The device this browser held locked before the last step. A lock cancels the person's links
    not used yet, this one too: nothing is made, with or without a PIN."""
    email = world.unique_email("locked-between")
    first_id, first_token = invite(cast, email=email)
    browser = Browser()
    response, _ = browser.activate(first_id, first_token)
    given(response.status_code == 200, "the browser is the person's device")
    second_id, second_token = invite(cast, by="admin", business="B", email=email)
    activation_id = browser.start(second_id, second_token).json()["activation_id"]
    locked = cast.client("owner_a").post(
        cast.page(cast.A, f"devices/{response.json()['device_id']}/revoke/"), headers=JSON
    )
    given(locked.status_code == 200, "the owner locked the device")
    refused = browser.post("/auth/activation/pin/", {"activation_id": activation_id, "label": "Synthetic"})
    assert refused.status_code in (400, 409), refused.content
    assert browser.register(activation_id, new_pin()).status_code in (400, 409)
    assert Device.objects.filter(person__email=email, revoked_at__isnull=True).count() == 0


def test_a_ceremony_that_ran_out_of_time_says_so_in_greek(cast):
    """An expired step or activation showed its bare code."""
    invitation_id, token = invite(cast)
    browser = Browser()
    activation_id = browser.start(invitation_id, token).json()["activation_id"]
    Activation.objects.filter(id=activation_id).update(expires_at=timezone.now() - timedelta(seconds=1))
    ended = browser.register(activation_id, new_pin())
    assert ended.json()["error"] == "activation_not_verified" and "έληξε" in ended.json()["message"]


def test_a_replacement_in_a_browser_that_holds_a_device_starts_again_after_its_lost_last_answer(cast):
    """A replacement opened on the person's other device; its last answer lost, the browser held the
    replaced key and the link was spent. Opened again, the link makes the new device."""
    import copy
    from apps.accounts.services import issue_invitation

    email = world.unique_email("replaces-here")
    invitation_id, token = invite(cast, email=email)
    browser = Browser()
    response, _old_pin = browser.activate(invitation_id, token)
    given(response.status_code == 200, "the browser is the person's device")
    with tenant_context(cast.A.id):
        invitation, token = issue_invitation(
            None, Person.objects.get(email=email), "helper", ["documents", "messages"]
        )
        Invitation.objects.filter(id=invitation.id).update(replaces_devices=True)
    started = browser.start(invitation.id, token)
    before = copy.deepcopy(browser.client.cookies)
    finished = browser.register(started.json()["activation_id"], new_pin(), label="Synthetic laptop")
    assert finished.status_code == 200, finished.content
    browser.client.cookies = before  # the last answer lost
    again, pin = browser.activate(invitation.id, token)
    assert again.status_code == 200, again.content
    assert Device.objects.filter(person__email=email, revoked_at__isnull=True).get().id == uuid.UUID(
        again.json()["device_id"]
    )
    browser.forget_session()
    assert browser.sign_in(pin).status_code == 200
    assert browser.get(cast.page(cast.A), headers=JSON).status_code == 200


def test_a_browser_that_holds_a_device_keeps_its_key_through_another_persons_link(cast):
    """A link for another person, refused in this browser, leaves the browser's device key alone."""
    first_id, first_token = invite(cast, email=world.unique_email("keeps"))
    browser = Browser()
    response, _ = browser.activate(first_id, first_token)
    given(response.status_code == 200, "the browser is a device")
    held = browser.cookie("device_key")
    second_id, second_token = invite(cast, by="admin", business="B", email=world.unique_email("other"))
    browser.start(second_id, second_token)  # refused for another person: nothing given
    assert browser.cookie("device_key") == held


def test_a_link_finished_on_the_browsers_own_device_keeps_its_key(cast):
    """A second business's link finished on the browser's own device made it a new device key; with that
    response lost, the browser held the old key and could no longer sign in."""
    email = world.unique_email("kept-key")
    first_id, first_token = invite(cast, by="admin", email=email)  # the office's link: its key may open B too
    browser = Browser()
    response, pin = browser.activate(first_id, first_token)
    given(response.status_code == 200, "the browser serves business A")
    held = browser.cookie("device_key")
    second_id, second_token = invite(cast, by="admin", business="B", email=email)
    given(browser.activate(second_id, second_token)[0].status_code == 200, "business B added to the device")
    assert browser.cookie("device_key") == held
    browser.client.cookies["device_key"] = held  # as if the second response never arrived
    browser.forget_session()
    assert browser.sign_in(pin).status_code == 200


def test_a_person_has_at_most_two_devices(cast):
    first_id, first_token = device_link(cast, "rep")
    assert Browser().activate(first_id, first_token)[0].status_code == 200
    second_response = cast.client("admin").post(
        cast.page(cast.A, "people/extra-device/"), {"person_id": cast.rep.pk}, headers=JSON
    )
    assert (
        second_response.status_code == 201
    )  # a link is given without counting; only two devices may be active
    second_id, second_token = link_parts(second_response.json()["activation_url"])
    response, _ = Browser().activate(second_id, second_token)
    assert response.status_code == 409 and response.json()["error"] == "device_limit"
    assert Device.objects.filter(person=cast.rep, revoked_at__isnull=True).count() == 2
    third = cast.client("admin").post(
        cast.page(cast.A, "people/extra-device/"), {"person_id": cast.rep.pk}, headers=JSON
    )
    assert third.status_code == 201  # it may be finished on one of the two; a third device is refused
    third_id, third_token = link_parts(third.json()["activation_url"])
    response, _ = Browser().activate(third_id, third_token)
    assert response.status_code == 409 and response.json()["error"] == "device_limit"
    assert Device.objects.filter(person=cast.rep, revoked_at__isnull=True).count() == 2


def test_a_link_for_a_person_with_two_devices_is_finished_on_one_of_them(cast):
    """The office could not issue another business's link to a person with two devices, though the device
    signed in that would finish it adds no third."""
    email = world.unique_email("two-devices")
    first_id, first_token = invite(cast, email=email)
    computer = Browser()
    given(computer.activate(first_id, first_token)[0].status_code == 200, "the computer serves A")
    second_id, second_token = invite(cast, by="admin", business="B", email=email)
    given(computer.activate(second_id, second_token)[0].status_code == 200, "and B")
    person = Person.objects.get(email=email)
    phone = Browser()
    extra = cast.client("admin").post(
        cast.page(cast.A, "people/extra-device/"), {"person_id": person.pk}, headers=JSON
    )
    given(extra.status_code == 201, "a link for the phone")
    given(
        phone.activate(*link_parts(extra.json()["activation_url"]))[0].status_code == 200,
        "the phone serves A",
    )
    given(Device.objects.filter(person=person, revoked_at__isnull=True).count() == 2, "two devices")
    for_b = cast.client("admin").post(
        cast.page(cast.B, "people/extra-device/"), {"person_id": person.pk}, headers=JSON
    )
    assert for_b.status_code == 201, for_b.content
    assert phone.activate(*link_parts(for_b.json()["activation_url"]))[0].status_code == 200
    assert Device.objects.filter(person=person, revoked_at__isnull=True).count() == 2
    assert phone.get(cast.page(cast.B), headers=JSON).status_code == 200


# DEVICE-06: a replacement locks the lost devices; a device opens what its person may open
# ----------------------------------


def test_a_replacement_locks_the_old_device_and_its_push_links(cast):
    old = cast.devices["owner_a"]
    with tenant_context(cast.A.id):
        binding = ChannelBinding.objects.create(
            person=cast.owner_a,
            business_id=cast.A.id,
            channel="webpush",
            address_enc=b"x",
            address_hash="h" * 64,
            device=old,
        )
    old_session = cast.client("owner_a")
    invitation_id, token = device_link(cast, "owner_a", replace=True)
    response, _ = Browser().activate(invitation_id, token)
    assert response.status_code == 200, response.content
    assert Device.objects.get(id=old.id).revoked_at
    assert ChannelBinding.objects.get(id=binding.id).revoked_at
    assert old_session.get(cast.page(cast.A), headers=JSON).status_code == 401


def test_a_new_device_opens_every_business_of_its_person_at_once(cast):
    """A device is only its person's key; nothing is carried over to a new one."""
    invitation_id, token = device_link(cast, "admin", by="admin", replace=True)
    browser = Browser()
    response, _ = browser.activate(invitation_id, token)
    assert response.status_code == 200, response.content
    assert browser.get(cast.page(cast.A), headers=JSON).status_code == 200
    assert browser.get(cast.page(cast.B), headers=JSON).status_code == 200


def test_an_owner_cannot_lock_a_device_of_the_offices_staff(cast):
    """Locked everywhere, it would close every client of the office: the office's devices are the office's to lock."""
    response = cast.client("owner_b").post(
        cast.page(cast.B, f"devices/{cast.devices['admin'].id}/revoke/"), headers=JSON
    )
    assert response.status_code == 403 and response.json()["error"] == "office_device"
    assert not Device.objects.get(id=cast.devices["admin"].id).revoked_at
    assert cast.client("admin").get(cast.page(cast.B), headers=JSON).status_code == 200


def test_an_owner_cannot_revoke_a_device_of_someone_outside_their_business(cast):
    response = cast.client("owner_b").post(
        cast.page(cast.B, f"devices/{cast.devices['owner_a'].id}/revoke/"), headers=JSON
    )
    assert response.status_code == 404
    assert not Device.objects.get(id=cast.devices["owner_a"].id).revoked_at


def test_a_lock_answers_with_the_people_page_and_says_the_device_was_locked(cast):
    """«Αποθηκεύτηκε.» and the locked device's row stayed on the page."""
    response = cast.client("owner_a").post(
        cast.page(cast.A, f"devices/{cast.devices['rep'].id}/revoke/"), headers=JSON
    )
    assert response.json() == {
        "revoked": True,
        "message": "Η συσκευή κλειδώθηκε.",
        "redirect": cast.page(cast.A, "people/"),
    }


def test_a_page_that_outlived_its_sign_in_is_told_in_greek(cast):
    """A page left open past the 12 hours showed «device_session_expired»."""
    client = cast.client("owner_a")
    session = client.session
    session["device_proved_at"] = 0
    session.save()
    answer = client.get(cast.page(cast.A), headers=JSON)
    assert answer.status_code == 401 and answer.json()["error"] == "device_session_expired"
    assert "συνδεθείτε ξανά" in str(answer.json())


def test_a_lock_stops_the_device_everywhere_and_cancels_the_links_made_before_it(cast):
    """A lost device simply receives nothing more, at any business. A link waiting in its mail would
    make a new device: a lock cancels the person's links not used yet; only a newer one makes a device."""
    world.member(cast.B, cast.rep, "representative", world.NO_PAYROLL)
    older = device_link(cast, "rep")
    locked = cast.client("owner_a").post(
        cast.page(cast.A, f"devices/{cast.devices['rep'].id}/revoke/"), headers=JSON
    )
    given(locked.status_code == 200, "the owner locked the rep's phone")
    phone = Browser()
    phone.client = cast.client("rep")  # the locked phone itself, still signed in
    assert phone.get(cast.page(cast.A), headers=JSON).status_code == 401
    assert phone.get(cast.page(cast.B), headers=JSON).status_code == 401
    refused, _ = phone.activate(*older)
    assert refused.status_code == 400 and refused.json()["error"] == "invalid_invitation"
    response, _ = phone.activate(*device_link(cast, "rep"))
    assert response.status_code == 200, response.content
    assert response.json()["device_id"] != str(
        cast.devices["rep"].id
    )  # a new device, the locked one stays locked
    assert phone.get(cast.page(cast.B), headers=JSON).status_code == 200


# DEVICE-07: forwarded identity only from the configured edge ------------------------------------------------------


def _starts(browser, count):
    codes = []
    for n in range(count):
        body = '{"invitation_id":"00000000-0000-4000-8000-%012d","token":"x","terms_version":"%s"}' % (
            n,
            TERMS_VERSION,
        )
        codes.append(
            browser.client.post(
                "/auth/activation/start/",
                data=body,
                content_type="application/json",
                headers={"x-real-ip": f"192.0.2.{n + 1}"},
            ).status_code
        )
    return codes


def test_a_forged_forwarded_address_does_not_escape_the_rate_limit(cast, settings):
    settings.TRUSTED_PROXY_NETWORKS = []
    codes = _starts(Browser(ip="198.51.100.7"), 21)
    assert codes[:20] == [400] * 20 and codes[20] == 429


def test_behind_the_configured_edge_the_real_address_counts(cast, settings):
    settings.TRUSTED_PROXY_NETWORKS = ["10.250.0.0/16"]
    assert set(_starts(Browser(ip="10.250.0.2"), 25)) == {400}


def test_the_worker_route_needs_the_private_listener_behind_the_edge(cast, settings):
    from django.test import Client

    settings.TRUSTED_PROXY_NETWORKS = ["10.250.0.0/16"]
    headers = world.worker_headers(cast.worker_token)
    edge = Client(REMOTE_ADDR="10.250.0.2")
    public = edge.post(
        cast.page(cast.A, "internal/jobs/claim/"),
        headers={**headers, "x-real-ip": "127.0.0.1", "x-techmerion-listener": "public"},
    )
    assert public.status_code == 403
    private = edge.post(
        cast.page(cast.A, "internal/jobs/claim/"),
        headers={**headers, "x-real-ip": "127.0.0.1", "x-techmerion-listener": "private"},
    )
    assert private.status_code == 200
    outsider = Client(REMOTE_ADDR="203.0.113.5")
    forged = outsider.post(
        cast.page(cast.A, "internal/jobs/claim/"),
        headers={**headers, "x-real-ip": "127.0.0.1", "x-techmerion-listener": "private"},
    )
    assert forged.status_code == 403


def test_sign_in_is_rate_limited_per_address(cast):
    browser = Browser(ip="198.51.100.9")
    codes = [browser.sign_in("135790").status_code for _ in range(31)]
    assert codes[:30] == [401] * 30 and codes[30] == 429


# DEVICE-08: one link, one device; a second use alerts the office --------------------------------------------------


def test_a_spent_link_is_refused_and_the_office_is_told_where_both_uses_came_from(cast):
    invitation_id, token = invite(cast)
    first = Browser(ip="10.1.1.1")
    response, _ = first.activate(invitation_id, token)
    assert response.status_code == 200
    second = Browser(ip="10.2.2.2")
    refused = second.start(invitation_id, token)
    assert refused.status_code == 409 and refused.json()["error"] == "invitation_already_used"
    # Which link it is (the day it was sent), what happened to it and what to do next.
    spent = Invitation.objects.get(id=invitation_id)
    said = refused.json()["message"]
    assert f"(της {timezone.localtime(spent.created_at):%d/%m, %H:%M})" in said
    assert f"μια συσκευή στις {timezone.localtime(spent.used_at):%d/%m, %H:%M}" in said
    assert "ανοίξτε εκείνον" in said and "καλέστε αμέσως το γραφείο" in said
    found = alerts(cast.A, "invitation_reused")
    assert len(found) == 1 and "10.1.1.1" in found[0].detail and "10.2.2.2" in found[0].detail
    assert second.start(invitation_id, token).status_code == 409
    assert len(alerts(cast.A, "invitation_reused")) == 1  # one open alert per link


def test_a_wrong_token_raises_no_alarm(cast):
    invitation_id, token = invite(cast)
    assert Browser().activate(invitation_id, token)[0].status_code == 200
    response = Browser().start(invitation_id, token[:-2] + "xy")
    assert response.status_code == 400 and response.json()["error"] == "invalid_invitation"
    assert alerts(cast.A, "invitation_reused") == []
    # Nor is it told that the link was used: only the whole link learns what happened to it.
    assert response.json()["message"].startswith("Ο σύνδεσμος δεν αναγνωρίστηκε.")


def test_an_expired_or_revoked_link_does_not_start_and_says_which_and_why(cast):
    """It must be clear what is at fault. The holder of the link is told the day it was sent and
    what ended it; the same link with a wrong token, or an id that does not exist, is told nothing of it."""
    invitation_id, token = invite(cast)
    Invitation.objects.filter(id=invitation_id).update(expires_at=timezone.now() - timedelta(seconds=1))
    expired = Browser().start(invitation_id, token).json()
    link = Invitation.objects.get(id=invitation_id)
    assert expired["error"] == "invalid_invitation"
    assert expired["message"] == (
        f"Αυτός ο σύνδεσμος (της {timezone.localtime(link.created_at):%d/%m, %H:%M}) έληξε στις "
        f"{timezone.localtime(link.expires_at):%d/%m, %H:%M}. Ζητήστε νέο από όποιον σας τον έστειλε."
    )
    other_id, other_token = invite(cast)
    Invitation.objects.filter(id=other_id).update(revoked_at=timezone.now())
    cancelled = Browser().start(other_id, other_token).json()
    assert cancelled["error"] == "invalid_invitation" and "ακυρώθηκε στις" in cancelled["message"]
    for unknown in (
        Browser().start(other_id, other_token[:-2] + "xy"),
        Browser().start(str(uuid.uuid4()), token),
    ):
        assert unknown.json() == {
            "error": "invalid_invitation",
            "message": "Ο σύνδεσμος δεν αναγνωρίστηκε. Ανοίξτε τον ολόκληρο, όπως ακριβώς σας ήρθε· αν πάλι δεν "
            "ανοίγει, ζητήστε νέο από όποιον σας τον έστειλε.",
        }


def test_a_link_lasts_three_days(cast):
    invitation_id, _token = invite(cast)
    invitation = Invitation.objects.get(id=invitation_id)
    assert (
        timedelta(days=3) - timedelta(minutes=1)
        < invitation.expires_at - invitation.created_at
        <= timedelta(days=3)
    )


def test_the_reuse_alert_names_the_device_this_link_activated(cast):
    invitation_id, token = device_link(cast, "rep")
    assert Browser(ip="10.3.3.3").activate(invitation_id, token)[0].status_code == 200
    Browser(ip="10.4.4.4").start(invitation_id, token)
    detail = alerts(cast.A, "invitation_reused")[0].detail
    assert "10.3.3.3" in detail and "10.4.4.4" in detail


def test_the_reuse_alert_names_where_the_link_was_used_when_the_device_was_kept(cast):
    email = world.unique_email("reuse-address")
    first_id, first_token = invite(cast, email=email)
    browser = Browser(ip="10.5.5.5")
    given(browser.activate(first_id, first_token)[0].status_code == 200, "the browser serves business A")
    second_id, second_token = invite(cast, by="admin", business="B", email=email)
    browser.client.defaults["REMOTE_ADDR"] = "10.6.6.6"  # the same phone, on another network
    given(
        browser.activate(second_id, second_token)[0].status_code == 200,
        "the device now serves business B too",
    )
    Browser(ip="10.7.7.7").start(second_id, second_token)
    detail = alerts(cast.B, "invitation_reused")[0].detail
    assert "10.6.6.6" in detail and "10.7.7.7" in detail and "10.5.5.5" not in detail


# DEVICE-09: the current terms, accepted and recorded ---------------------------------------------------------------


def test_an_activation_on_old_terms_does_not_start(cast):
    invitation_id, token = invite(cast)
    response = Browser().start(invitation_id, token, terms="2020-01-01")
    assert response.status_code == 409 and response.json()["error"] == "terms_outdated"


def test_an_office_page_is_come_back_to_after_sign_in_or_new_terms_and_never_another_site(cast):
    """A bookmark of «Ρυθμίσεις γραφείου» or «Προσωπικό» came back to the first
    page after the PIN or the new terms, because only a client's pages were taken as a way back."""
    from pathlib import Path
    from apps.accounts.views import _next_path

    for kept in ("/office/", "/office/settings/", "/office/staff/", "/office/send/?q=abc"):
        assert _next_path(kept) == kept
    for refused in (
        "//example.test/office/",
        "https://example.test/office/",
        "/office",
        "/office/../b/",
        "/officers/",
        "/office/\\example.test",
        "/office/?next=//example.test",
    ):
        assert _next_path(refused) == "/", refused
    # The sign-in page's script takes the same paths (static/auth.js): the two patterns are kept alike.
    script = (Path(__file__).parents[2] / "static" / "auth.js").read_text(encoding="utf-8")
    assert r"/^(\/b\/[0-9a-f-]{36}|\/office)\/[A-Za-z0-9_\/.-]*(\?[A-Za-z0-9_.:=&%~-]{1,1200})?$/" in script
    signed_out = cast.client("admin")
    del signed_out.cookies["device_binding"]
    page = signed_out.get("/office/staff/")
    assert page.status_code == 302 and page["Location"] == "/?next=%2Foffice%2Fstaff%2F"
    Person.objects.filter(pk=cast.admin.pk).update(terms_version="2020-01-01")
    client = cast.client("admin")
    page = client.get("/office/settings/")
    assert page.status_code == 302 and page["Location"] == "/terms/?next=%2Foffice%2Fsettings%2F"
    assert 'name="next" value="/office/settings/"' in client.get(page["Location"]).content.decode()
    accepted = client.post("/terms/accept/", {"version": TERMS_VERSION, "next": "/office/settings/"})
    assert accepted.status_code == 302 and accepted["Location"] == "/office/settings/"
    assert client.get("/office/settings/").status_code == 200


def test_new_terms_stop_every_page_until_accepted(cast):
    Person.objects.filter(pk=cast.owner_a.pk).update(terms_version="2020-01-01")
    client = cast.client("owner_a")
    assert client.get(cast.page(cast.A), headers=JSON).json()["error"] == "terms_acceptance_required"
    page = client.get(cast.page(cast.A, "documents/"))
    assert page.status_code == 302 and page["Location"].startswith("/terms/?next=")
    accepted = client.post(
        "/terms/accept/", {"version": TERMS_VERSION, "next": cast.page(cast.A, "documents/")}
    )
    assert accepted.status_code == 302 and accepted["Location"] == cast.page(cast.A, "documents/")
    assert client.get(cast.page(cast.A), headers=JSON).status_code == 200
    with tenant_context(cast.A.id):
        assert AuditEvent.objects.filter(
            event="terms.accepted", actor=cast.owner_a, metadata__version=TERMS_VERSION
        ).exists()


@pytest.mark.parametrize(
    "target",
    [
        "//evil.example/",
        "https://evil.example/",
        "/b/../office/",
        "/b/00000000-0000-0000-0000-000000000000/../../x",
        "javascript:alert(1)",
    ],
)
def test_accepting_the_terms_never_redirects_off_site(cast, target):
    Person.objects.filter(pk=cast.owner_a.pk).update(terms_version="2020-01-01")
    response = cast.client("owner_a").post("/terms/accept/", {"version": TERMS_VERSION, "next": target})
    assert response.status_code == 302 and response["Location"] == "/"


def test_an_old_page_cannot_accept_newer_terms(cast):
    Person.objects.filter(pk=cast.owner_a.pk).update(terms_version="2020-01-01")
    response = cast.client("owner_a").post("/terms/accept/", {"version": "2020-01-01"}, headers=JSON)
    assert response.status_code == 409


def test_an_activation_started_on_older_terms_cannot_finish_after_they_change(cast, monkeypatch):
    invitation_id, token = invite(cast)
    browser = Browser()
    activation_id = browser.start(invitation_id, token).json()["activation_id"]
    monkeypatch.setattr("apps.accounts.services.TERMS_VERSION", "2099-01-01")
    refused = browser.register(activation_id, new_pin())
    assert refused.json()["error"] == "activation_not_verified"
    restarted = browser.start(invitation_id, token, terms="2099-01-01")  # a fresh acceptance replaces it
    assert restarted.status_code == 200 and restarted.json()["activation_id"] != activation_id


# DEVICE-10: whoever holds a link becomes that person ---------------------------------------------------------------


def test_rejected_invite_probes_consume_the_callers_quota_and_renewal_shares_it(cast):
    invitation_id, _token = invite(cast)
    client = cast.client("owner_a")
    url = cast.page(cast.A, "people/invite/")
    known = {"email": cast.owner_b.email, "role": "helper", "rights": "documents"}
    for _ in range(29):
        response = client.post(url, known, headers=JSON)
        assert response.status_code == 409 and response.json()["error"] == "invitee_known_elsewhere"
    fresh_email = world.unique_email("rate-limited")
    # A fresh session/device-bound client must not reset a person's failed-attempt count.
    for email in (cast.owner_b.email, fresh_email):
        response = cast.client("owner_a").post(url, {**known, "email": email}, headers=JSON)
        assert response.status_code == 429 and response.json()["error"] == "rate_limited"
    assert not Person.objects.filter(email=fresh_email).exists()
    renewed = client.post(cast.page(cast.A, f"people/invitations/{invitation_id}/renew/"), {}, headers=JSON)
    assert renewed.status_code == 429
    assert Invitation.objects.get(id=invitation_id).revoked_at is None
    invite(cast, by="owner_b", business="B")  # unrelated onboarding is still available
    invite(cast, by="admin")  # office assistance is independently limited
    from apps.accounts.models import RateBucket
    from core.crypto import token_digest
    from django.conf import settings

    key = token_digest(settings.TOKEN_PEPPER, f"invitation-person:{cast.owner_a.pk}", "rate")
    RateBucket.objects.filter(key=key).update(reset_at=timezone.now() - timedelta(seconds=1))
    invite(cast)  # normal invitations recover when the window expires


@pytest.mark.parametrize("target", ["clerk", "owner_b", "rep", "admin2"])
def test_a_client_link_never_reaches_someone_known_elsewhere(cast, target):
    response = cast.client("owner_a").post(
        cast.page(cast.A, "people/invite/"),
        {"email": cast.people[target].email, "role": "helper", "rights": "documents"},
        headers=JSON,
    )
    assert response.status_code == 409 and response.json()["error"] == "invitee_known_elsewhere"


def test_a_client_link_never_reaches_someone_another_client_invited(cast):
    email = world.unique_email("shared")
    invite(cast, by="owner_b", business="B", email=email)
    response = cast.client("owner_a").post(
        cast.page(cast.A, "people/invite/"),
        {"email": email, "role": "helper", "rights": "documents"},
        headers=JSON,
    )
    assert response.status_code == 409


def test_a_client_link_held_by_someone_who_became_staff_does_not_activate(cast):
    invitation_id, token = invite(cast)
    FirmStaff.objects.create(
        firm=cast.firm, person=Invitation.objects.get(id=invitation_id).person, role="staff"
    )
    response, _ = Browser().activate(invitation_id, token)
    assert response.status_code == 409 and response.json()["error"] == "invitee_known_elsewhere"


def test_an_address_longer_than_a_person_keeps_is_refused_not_a_server_error(cast):
    """The check allowed 320 characters and a person's address is kept in 254, so a longer one was a server error."""
    address = "a" * 64 + "@" + ".".join(["b" * 63, "c" * 63, "d" * 63]) + ".gr"
    refused = cast.client("owner_a").post(
        cast.page(cast.A, "people/invite/"),
        {"email": address, "role": "helper", "rights": "documents,messages"},
        headers=JSON,
    )
    assert refused.status_code == 400 and refused.json()["error"] == "invalid_email"


def test_an_email_a_client_link_reached_does_not_become_staff(cast):
    email = world.unique_email("client")
    invite(cast, email=email)
    response = cast.client("admin").post("/office/staff/", {"email": email}, headers=JSON)
    assert response.status_code == 409 and response.json()["error"] == "person_has_client_account"


def test_only_a_firm_administrator_issues_device_links(cast):
    response = cast.client("clerk").post(
        cast.page(cast.A, "people/extra-device/"),
        {"person_id": cast.admin.pk, "replace": "true"},
        headers=JSON,
    )
    assert response.status_code == 403 and response.json()["error"] == "office_admin_required"
    assert not Invitation.objects.filter(person=cast.admin).exists()


def test_an_owner_cannot_appoint_another_owner(cast):
    response = cast.client("owner_a").post(
        cast.page(cast.A, "people/invite/"),
        {"email": world.unique_email("owner"), "role": "owner", "rights": "documents"},
        headers=JSON,
    )
    assert response.status_code == 403 and response.json()["error"] == "owner_replacement_requires_office"


def test_signing_in_or_accepting_the_terms_comes_back_with_what_the_page_was_asked(cast):
    """«Ρωτήστε το γραφείο» after the session ended came back without what it asked about; only plain fields
    of a page's own come back, never another site."""
    from urllib.parse import parse_qs, urlsplit

    client = cast.client("owner_a")
    del client.cookies["device_binding"]
    asked = cast.page(cast.A, "messages/") + "?ref=document:SYNTHETIC-1&before=x%2Fy&other=1"
    page = client.get(asked)
    back = parse_qs(urlsplit(page["Location"]).query)["next"][0]
    assert (
        back == cast.page(cast.A, "messages/") + "?ref=document%3ASYNTHETIC-1"
    )  # not `before` (a slash), not `other`
    Person.objects.filter(pk=cast.owner_a.pk).update(terms_version="2020-01-01")
    accepted = cast.client("owner_a").post("/terms/accept/", {"version": TERMS_VERSION, "next": back})
    assert accepted.status_code == 302 and accepted["Location"] == back
    for elsewhere in (back.replace("/b/", "//evil.example/b/"), back + "&x=a/b", back + "#x"):
        refused = cast.client("owner_a").post("/terms/accept/", {"version": TERMS_VERSION, "next": elsewhere})
        assert refused["Location"] == "/", elsewhere
    # A figure's Greek name, an earlier year, «όλες» and the notices' kind come back too.
    Person.objects.filter(pk=cast.owner_a.pk).update(terms_version=TERMS_VERSION)
    client.cookies.pop("device_binding", None)
    asked = (
        cast.page(cast.A, "messages/")
        + "?ref=figure:SYNTHETIC:%CE%88%CF%83%CE%BF%CE%B4%CE%B1%20(%CE%BC%CE%AE%CE%BD%CE%B1%CF%82)"
        "&year=2025&all=1&kind=security&year_x=1&ref_x=%00"
    )
    back = parse_qs(urlsplit(client.get(asked)["Location"]).query)["next"][0]
    assert parse_qs(urlsplit(back).query) == {
        "ref": ["figure:SYNTHETIC:Έσοδα (μήνας)"],
        "year": ["2025"],
        "all": ["1"],
        "kind": ["security"],
    }
    Person.objects.filter(pk=cast.owner_a.pk).update(terms_version="2020-01-01")
    accepted = cast.client("owner_a").post("/terms/accept/", {"version": TERMS_VERSION, "next": back})
    assert accepted["Location"] == back
    junk = cast.page(cast.A, "messages/") + "?year=20x5&all=2&kind=Security&ref=a%0Ab"
    client.cookies.pop("device_binding", None)
    assert parse_qs(urlsplit(client.get(junk)["Location"]).query)["next"][0] == cast.page(cast.A, "messages/")


def test_a_reminders_link_comes_back_to_its_day_after_signing_in(cast):
    """A notice's link names its day on the first page's calendar (`?day=...#calendar`). Opened signed
    out, it came back to the first page without the day. The day and the month come back, each only in its own
    form; the sign-in page and the terms page both take the path."""
    from urllib.parse import parse_qs, urlsplit

    from apps.accounts.views import _next_path

    client = cast.client("owner_a")
    del client.cookies["device_binding"]
    first = cast.page(cast.A)
    back = parse_qs(urlsplit(client.get(first + "?day=2026-12-18&month=2026-12&other=1")["Location"]).query)[
        "next"
    ][0]
    assert back == first + "?day=2026-12-18&month=2026-12"
    assert _next_path(back) == back
    only_day = parse_qs(urlsplit(client.get(first + "?day=2026-12-18")["Location"]).query)["next"][0]
    assert only_day == first + "?day=2026-12-18"
    for junk in (
        "day=2026-12-18x",
        "day=18/12/2026",
        "day=20261218",
        "month=2026-12-18",
        "month=12",
        "day=&month=",
    ):
        assert parse_qs(urlsplit(client.get(first + "?" + junk)["Location"]).query)["next"][0] == first, junk
    Person.objects.filter(pk=cast.owner_a.pk).update(terms_version="2020-01-01")
    accepted = cast.client("owner_a").post("/terms/accept/", {"version": TERMS_VERSION, "next": back})
    assert accepted.status_code == 302 and accepted["Location"] == back


# Every link that can still make a device ends with a lock or a replacement ------------------------------------


def computer_device(browser):
    return Device.objects.get(id=browser.cookie("device_key").partition(".")[0])


def test_a_replacement_cancels_an_older_link_still_waiting_in_the_lost_phones_mail(cast):
    """The older link made a second live key after the replacement, reopening every client."""
    older_id, older_token = device_link(cast, "owner_a")
    new_id, new_token = device_link(cast, "owner_a", replace=True)
    replaced, _ = Browser().activate(new_id, new_token)
    given(replaced.status_code == 200, "the replacement is in use")
    assert Invitation.objects.get(id=older_id).revoked_at
    again, _ = Browser().activate(older_id, older_token)
    assert again.status_code != 200
    assert Device.objects.filter(person=cast.owner_a, revoked_at__isnull=True).count() == 1


def test_a_lock_cancels_a_link_whose_device_was_never_opened(cast):
    """A link that made a device never opened starts over (begin_activation); a lock of the person's other
    device left it able to make a new one."""
    email = world.unique_email("never-opened")
    first_id, first_token = invite(cast, email=email)
    computer = Browser()
    given(computer.activate(first_id, first_token)[0].status_code == 200, "the computer is in use")
    person = Person.objects.get(email=email)
    extra_id, extra_token = link_parts(
        cast.client("admin")
        .post(cast.page(cast.A, "people/extra-device/"), {"person_id": person.pk}, headers=JSON)
        .json()["activation_url"]
    )
    phone = Browser()
    started = phone.start(extra_id, extra_token)
    made = phone.register(started.json()["activation_id"], new_pin(), label="Synthetic")
    given(made.status_code == 200, "the phone's device was made but never opened")
    locked = cast.client("owner_a").post(
        cast.page(cast.A, f"devices/{computer_device(computer).id}/revoke/"), headers=JSON
    )
    given(locked.status_code == 200, "the owner locks the computer")
    assert Invitation.objects.get(id=extra_id).revoked_at
    assert Browser().start(extra_id, extra_token).status_code != 200


# A key made with a client owner's link opens one client only ------


def test_a_key_made_with_an_owners_link_stops_when_its_person_joins_another_client(cast):
    """The owner saw the link and could hold the key it made; once the person is at B too, that key
    would open B. The office's link for B locks it, and the person's new device is the office's."""
    email = world.unique_email("owner-made")
    a_id, a_token = invite(cast, email=email)
    holder = Browser()
    given(holder.activate(a_id, a_token)[0].status_code == 200, "a key made with A's owner's link")
    made = computer_device(holder)
    given(made.client_made, "marked as the owner's")
    b_id, b_token = invite(cast, by="admin", business="B", email=email)
    person = Browser()
    joined, _ = person.activate(b_id, b_token)
    assert joined.status_code == 200, joined.content
    assert Device.objects.get(id=made.id).revoked_at
    assert holder.get(cast.page(cast.B), headers=JSON).status_code == 401
    assert holder.get(cast.page(cast.A), headers=JSON).status_code == 401
    assert person.get(cast.page(cast.B), headers=JSON).status_code == 200
    assert person.get(cast.page(cast.A), headers=JSON).status_code == 200
    assert not computer_device(person).client_made
    with tenant_context(cast.A.id):  # A's owner is told the key stopped
        assert AuditEvent.objects.filter(event="device.revoked", object_id=str(made.id)).exists()


def test_a_key_made_at_a_former_client_stops_when_its_person_joins_another(cast):
    """The person left A first; A's owner still held the key A's link made, and it opened B. Leaving
    does not take the key back: the office's link for B locks it, and the person is told at B."""
    from apps.accounts.services import end_membership
    from apps.notifications.models import Notification

    email = world.unique_email("former-client")
    a_id, a_token = invite(cast, email=email)
    holder = Browser()
    given(holder.activate(a_id, a_token)[0].status_code == 200, "a key made with A's owner's link")
    made = computer_device(holder)
    with tenant_context(cast.A.id):
        member = Membership.objects.get(person__email=email)
        member.active = False
        member.save(update_fields=["active", "updated_at"])
        end_membership(member)
    b_id, b_token = invite(cast, by="admin", business="B", email=email)
    joined, _ = Browser().activate(b_id, b_token)
    assert joined.status_code == 200, joined.content
    assert Device.objects.get(id=made.id).revoked_at
    assert holder.get(cast.page(cast.B), headers=JSON).status_code == 401
    with tenant_context(cast.B.id):
        event = AuditEvent.objects.get(event="device.revoked", object_id=str(made.id))
        assert (event.metadata["security"], event.metadata["by"]) == ("device_locked", "office")
        assert Notification.objects.filter(recipient__email=email, event_key=f"security:{event.id}").exists()


def test_the_browser_holding_an_owners_key_gets_the_offices_key_for_the_second_client(cast):
    """The same browser goes on: the office's link makes a new device in it, and the owner's key is locked."""
    email = world.unique_email("same-browser")
    a_id, a_token = invite(cast, email=email)
    browser = Browser()
    given(browser.activate(a_id, a_token)[0].status_code == 200, "a key made with A's owner's link")
    made = computer_device(browser)
    b_id, b_token = invite(cast, by="admin", business="B", email=email)
    joined, _ = browser.activate(b_id, b_token)
    assert joined.status_code == 200, joined.content
    assert Device.objects.get(id=made.id).revoked_at
    assert computer_device(browser).id != made.id and not computer_device(browser).client_made
    assert browser.get(cast.page(cast.A), headers=JSON).status_code == 200
    assert browser.get(cast.page(cast.B), headers=JSON).status_code == 200


def test_an_owners_link_not_used_yet_ends_when_its_person_joins_another_client(cast):
    """An unused A link redeemed after B made a key for someone at two clients."""
    email = world.unique_email("owner-unused")
    a_id, a_token = invite(cast, email=email)
    b_id, b_token = invite(cast, by="admin", business="B", email=email)
    given(Browser().activate(b_id, b_token)[0].status_code == 200, "the person joins B")
    late, _ = Browser().activate(a_id, a_token)
    assert late.status_code != 200
    assert Device.objects.filter(person__email=email, revoked_at__isnull=True).count() == 1


def test_an_owners_link_is_refused_for_someone_at_another_client(cast):
    """Checked again when it is opened and finished, not only when it is given."""
    email = world.unique_email("owner-refused")
    a_id, a_token = invite(cast, email=email)
    b_id, b_token = invite(cast, by="admin", business="B", email=email)
    given(Browser().activate(b_id, b_token)[0].status_code == 200, "the person joins B")
    Invitation.objects.filter(id=a_id).update(revoked_at=None)  # as if it had not been cancelled
    refused = Browser().start(a_id, a_token)
    assert refused.status_code == 409 and refused.json()["error"] == "invitee_known_elsewhere"


# Who may lock ---------------------------------------------------------------------------------------------


def test_a_person_locks_their_own_lost_device_from_their_other_one(cast):
    """A helper, without the people page, locks their own phone from the computer."""
    phone = cast.devices["helper"]
    computer_id, computer_token = device_link(cast, "helper")
    computer = Browser()
    given(computer.activate(computer_id, computer_token)[0].status_code == 200, "the helper's computer")
    page = computer.get(cast.page(cast.A, "notifications/"))
    assert f"devices/{phone.id}/revoke/" in page.content.decode()
    locked = computer.post(cast.page(cast.A, f"devices/{phone.id}/revoke/"))
    assert locked.status_code == 200, locked.content
    assert Device.objects.get(id=phone.id).revoked_at
    others = computer.post(cast.page(cast.A, f"devices/{cast.devices['rep'].id}/revoke/"))
    assert others.status_code in (403, 404)
    assert not Device.objects.get(id=cast.devices["rep"].id).revoked_at


def test_an_owner_cannot_lock_the_device_of_a_deactivated_member_of_staff(cast):
    """Deactivated for now, the person keeps their devices for reinstatement."""
    FirmStaff.objects.filter(person=cast.clerk).update(active=False)
    with tenant_context(cast.B.id):
        Membership.objects.create(person=cast.clerk, role="staff", rights=["documents"])
    refused = cast.client("owner_b").post(
        cast.page(cast.B, f"devices/{cast.devices['clerk'].id}/revoke/"), headers=JSON
    )
    assert refused.status_code == 403 and refused.json()["error"] == "office_device"
    assert not Device.objects.get(id=cast.devices["clerk"].id).revoked_at


def test_an_office_administrator_locks_one_staff_device_from_the_staff_page(cast):
    """The lock existed, but no page offered it."""
    staff = FirmStaff.objects.get(person=cast.clerk)
    admin = cast.client("admin")
    page = admin.get("/office/staff/")
    action = f"/office/staff/{staff.id}/devices/{cast.devices['clerk'].id}/lock/"
    assert action in page.content.decode()
    locked = admin.post(action, headers=JSON)
    assert locked.status_code == 200, locked.content
    assert Device.objects.get(id=cast.devices["clerk"].id).revoked_at
    assert FirmStaff.objects.get(id=staff.id).active  # the person stays; only that device stops
    assert cast.client("clerk").get(cast.page(cast.A), headers=JSON).status_code == 401
    other = FirmStaff.objects.get(person=cast.admin2)
    assert (
        admin.post(
            f"/office/staff/{other.id}/devices/{cast.devices['admin2'].id}/lock/", headers=JSON
        ).status_code
        == 404
    )


def test_a_restarted_link_locks_its_unused_device_with_the_usual_record(cast):
    """The device never used was locked with only a local note; the owner had been told of it."""
    import copy

    invitation_id, token = invite(cast)
    browser = Browser()
    started = browser.start(invitation_id, token)
    before = copy.deepcopy(browser.client.cookies)
    made = browser.register(started.json()["activation_id"], new_pin(), label="Synthetic")
    given(made.status_code == 200, "made, its answer about to be lost")
    browser.client.cookies = before
    again, _ = browser.activate(invitation_id, token)
    given(again.status_code == 200, "the link started over")
    with tenant_context(cast.A.id):
        event = AuditEvent.objects.get(event="device.revoked", object_id=made.json()["device_id"])
    # The person's own doing, not «a change at another business»
    assert event.actor.email == Invitation.objects.get(id=invitation_id).person.email


def test_a_link_restarted_as_its_device_is_first_opened_stays_spent(cast, monkeypatch):
    """The restart read the device as never used, the first page opened it, and the link started over
    anyway, with that device still live."""
    import copy
    from apps.accounts import services

    invitation_id, token = invite(cast)
    browser = Browser()
    started = browser.start(invitation_id, token)
    before = copy.deepcopy(browser.client.cookies)
    made = browser.register(started.json()["activation_id"], new_pin(), label="Synthetic")
    given(made.status_code == 200, "made, its answer about to be lost")
    never_used = services._never_used

    def opened_meanwhile(invitation):  # the first browser opens its first page just before the lock
        Device.objects.filter(id=invitation.device_id).update(confirmed_at=timezone.now())
        return never_used(invitation)

    monkeypatch.setattr(services, "_never_used", opened_meanwhile)
    browser.client.cookies = before
    again = browser.start(invitation_id, token)
    assert again.status_code == 409 and again.json()["error"] == "invitation_already_used"
    invitation = Invitation.objects.get(id=invitation_id)
    assert invitation.used_at and str(invitation.device_id) == made.json()["device_id"]
    assert Device.objects.get(id=made.json()["device_id"]).revoked_at is None


# DEVICE-12: on Windows the app, never the browser; a device without a working key is asked for no PIN ---------------

WINDOWS = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36"
WINDOWS_APP = WINDOWS + " TechmerionOne/1.0.10.0"  # as the Windows app names itself to the pages
MAC = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 "
    "Safari/605.1.15"
)
APP_ONLY = "ανοίγει μόνο από την εφαρμογή του"


def named(agent):
    """A browser that names itself so (the Windows app, a browser on Windows, Safari on a Mac)."""
    browser = Browser()
    browser.client.defaults["HTTP_USER_AGENT"] = agent
    return browser


def offered(settings, tmp_path):
    """This server offers the Windows app for download (settings.WINDOWS_APP_FILE), as the live copy does."""
    package = tmp_path / "TechmerionOne.msix"
    package.write_bytes(b"PK SYNTHETIC-WINDOWS-APP")
    settings.WINDOWS_APP_FILE = str(package)


def test_on_windows_the_link_activates_the_app_and_never_the_browser(cast, settings, tmp_path):
    """With the app just installed, the link's page activated the browser beside it, and the app
    asked for a PIN it could not have. Where the app is offered, a browser on Windows shows its two steps and starts
    no activation; the link stays whole for the app."""
    offered(settings, tmp_path)
    invitation_id, token = invite(cast)
    chrome = named(WINDOWS)
    page = chrome.get(f"/activate/{invitation_id}/").content.decode()
    assert 'href="/app/windows/"' in page and "data-handoff" in page
    assert 'id="activation-form"' not in page and 'id="pin-form"' not in page, (
        "the browser has no form of its own"
    )
    refused = chrome.start(invitation_id, token)
    assert refused.status_code == 409 and refused.json()["error"] == "windows_app_only"
    assert "Άνοιγμα στην εφαρμογή" in refused.json()["message"]
    assert not Invitation.objects.get(id=invitation_id).used_at, "nothing of the link is spent"
    assert not Activation.objects.filter(invitation_id=invitation_id).exists()
    assert chrome.cookie("device_key") is None

    # The same link inside the app: its page has the form, and the device is made there.
    inside = named(WINDOWS_APP)
    page = inside.get(f"/activate/{invitation_id}/").content.decode()
    assert 'id="activation-form"' in page and 'id="pin-form"' in page and 'href="/app/windows/"' not in page
    response, pin = inside.activate(invitation_id, token)
    assert response.status_code == 200, response.content
    inside.forget_session()
    assert inside.sign_in(pin).status_code == 200

    # A Mac and a phone have no program of ours: their browser keeps the form and activates.
    other, ticket = invite(cast)
    safari = named(MAC)
    assert 'id="activation-form"' in safari.get(f"/activate/{other}/").content.decode()
    response, _ = safari.activate(other, ticket)
    assert response.status_code == 200, response.content


def test_a_browser_on_windows_still_activates_where_the_app_is_not_offered(cast, settings):
    settings.WINDOWS_APP_FILE = ""
    invitation_id, token = invite(cast)
    chrome = named(WINDOWS)
    assert 'id="activation-form"' in chrome.get(f"/activate/{invitation_id}/").content.decode()
    response, _ = chrome.activate(invitation_id, token)
    assert response.status_code == 200, response.content


def test_the_sign_in_page_is_told_whether_this_browser_holds_a_working_key(cast):
    """An app never activated asked for a PIN and refused every one. The device key travels to
    /auth/ only, so the page's script asks there, and without a working key it shows how the device is activated."""
    invitation_id, token = invite(cast)
    browser = Browser()
    fresh = browser.get("/auth/device/")
    assert fresh.status_code == 200 and fresh.json() == {"activated": False}
    assert fresh["Cache-Control"] == "no-store" and "device_key" not in fresh.cookies
    response, pin = browser.activate(invitation_id, token)
    assert response.status_code == 200, response.content
    browser.forget_session()
    assert browser.get("/auth/device/").json() == {"activated": True}, (
        "signed out, the device still holds its key"
    )
    assert Browser().get("/auth/device/").json() == {"activated": False}, "another browser holds none"
    assert browser.client.post("/auth/device/").status_code == 405
    assert browser.sign_in(pin).status_code == 200, "asking changed nothing"
    browser.forget_session()
    Device.objects.filter(id=response.json()["device_id"]).update(revoked_at=timezone.now())
    assert browser.get("/auth/device/").json() == {"activated": False}, (
        "a locked device has no PIN to ask for"
    )
    assert browser.sign_in(pin).json()["error"] == "device_not_approved"


def test_the_sign_in_page_says_how_a_device_is_activated_and_on_windows_names_the_app(
    cast, settings, tmp_path
):
    settings.WINDOWS_APP_FILE = ""
    page = named(WINDOWS).get("/").content.decode()
    assert 'id="pin-login"' in page and 'id="not-activated" hidden' in page
    assert "data-in-app hidden" in page and "data-in-browser hidden" in page and APP_ONLY not in page
    offered(settings, tmp_path)
    assert APP_ONLY in named(WINDOWS).get("/").content.decode(), "a browser on Windows is sent to the app"
    assert APP_ONLY not in named(WINDOWS_APP).get("/").content.decode()
    assert APP_ONLY not in named(MAC).get("/").content.decode()


# A new link for a person at a business ends their earlier unused links there ----------------------


def test_an_invitation_sent_again_to_correct_the_rights_ends_the_first_link(cast):
    """The pages show only the newest link; the older one, opened first, gave the rights it was made with."""
    email = world.unique_email("corrected")
    first = invite(cast, by="admin", email=email, rights=("documents", "messages", "payroll"))
    second = invite(cast, by="admin", email=email, rights=("documents",))
    refused = Browser().start(*first)
    assert refused.status_code == 400 and refused.json()["error"] == "invalid_invitation"
    assert (
        Invitation.objects.get(id=first[0]).revoked_at and not Invitation.objects.get(id=second[0]).revoked_at
    )
    assert Browser().activate(*second)[0].status_code == 200
    with tenant_context(cast.A.id):
        assert Membership.objects.get(person__email=email).rights == ["documents"]
        assert AuditEvent.objects.filter(event="invitation.superseded", object_id=first[0]).count() == 1


def test_an_activation_started_on_the_first_link_cannot_finish_after_a_newer_link(cast):
    email = world.unique_email("in-progress")
    first = invite(cast, email=email)
    browser = Browser()
    started = browser.start(*first)
    given(started.status_code == 200, "the first link's activation is under way")
    second = invite(cast, email=email)
    finished = browser.register(started.json()["activation_id"], new_pin())
    assert finished.status_code != 200, finished.content
    assert not Device.objects.filter(person__email=email).exists()
    with tenant_context(cast.A.id):
        assert not Membership.objects.filter(person__email=email).exists()
    assert Browser().activate(*second)[0].status_code == 200


def test_a_newer_link_at_another_business_leaves_the_first_business_link_working(cast):
    email = world.unique_email("two-links")
    first = invite(cast, by="admin", email=email)
    second = invite(cast, by="admin", business="B", email=email)
    assert Invitation.objects.get(id=first[0]).revoked_at is None
    browser = Browser()
    assert browser.activate(*first)[0].status_code == 200
    assert browser.activate(*second)[0].status_code == 200
    for business in (cast.A, cast.B):
        assert browser.get(cast.page(business), headers=JSON).status_code == 200


def test_a_second_device_link_for_a_member_ends_the_first(cast):
    first = device_link(cast, "rep")
    second = device_link(cast, "rep", replace=True)
    refused = Browser().start(*first)
    assert refused.status_code == 400 and refused.json()["error"] == "invalid_invitation"
    assert Browser().activate(*second)[0].status_code == 200


def test_a_member_of_staff_saved_again_before_their_first_device_keeps_one_link(cast):
    staff = cast.client("admin").post("/office/staff/", {"email": world.unique_email("staff")}, headers=JSON)
    given(staff.status_code == 201, staff.content)
    first = link_parts(staff.json()["activation_url"])
    where = Invitation.objects.get(id=first[0]).business_id
    again = cast.client("admin").post(
        "/office/assignments/",
        {"staff_id": staff.json()["staff_id"], "business_id": str(where), "rights": ["documents"]},
        headers=JSON,
    )
    assert again.status_code == 201 and again.json().get("activation_url"), again.content
    second = link_parts(again.json()["activation_url"])
    assert second[0] != first[0]
    refused = Browser().start(*first)
    assert refused.status_code == 400 and refused.json()["error"] == "invalid_invitation"
    assert Browser().activate(*second)[0].status_code == 200


# X1, second review: a page opened before a correction cannot give the earlier rights back --------------


def renew(cast, invitation_id, by="admin"):
    return cast.client(by).post(
        cast.page(cast.A, f"people/invitations/{invitation_id}/renew/"), {}, headers=JSON
    )


def invite_form_moment(cast, by="admin"):
    """What the invite form of the people page carries: the moment its page was made."""
    page = cast.client(by).get(cast.page(cast.A, "people/")).content.decode()
    form = page.split('people/invite/" data-async>', 1)[1].split("</form>", 1)[0]
    return re.search(r'name="seen" value="([^"]+)"', form)[1]


def send_invite_form(cast, email, rights, seen, by="admin"):
    return cast.client(by).post(
        cast.page(cast.A, "people/invite/"),
        {"email": email, "role": "helper", "rights": ",".join(rights), "seen": seen},
        headers=JSON,
    )


def test_a_link_that_a_newer_one_replaced_cannot_be_renewed(cast):
    """The office page opened before the correction still shows the first link with its «Νέα πρόσκληση»: pressed,
    it made a fresh link with the first link's rights and ended the corrected one."""
    email = world.unique_email("stale-renewal")
    first = invite(cast, by="admin", email=email, rights=("documents", "messages", "payroll"))
    second = invite(cast, by="admin", email=email, rights=("documents",))
    refused = renew(cast, first[0])
    assert refused.status_code == 409 and refused.json()["error"] == "invitation_not_current", refused.content
    assert Invitation.objects.filter(person__email=email).count() == 2
    assert Invitation.objects.get(id=second[0]).revoked_at is None
    assert Browser().activate(*second)[0].status_code == 200
    with tenant_context(cast.A.id):
        assert Membership.objects.get(person__email=email).rights == ["documents"]
        assert not AuditEvent.objects.filter(event="invitation.renewed", object_id=first[0]).exists()


def test_a_renewal_pressed_twice_leaves_the_one_new_link_working(cast):
    email = world.unique_email("renewed-twice")
    first = invite(cast, by="admin", email=email)
    renewed = renew(cast, first[0])
    assert renewed.status_code == 201, renewed.content
    again = renew(cast, first[0])  # the same button of the same page, or its answer lost and sent again
    assert again.status_code == 409 and again.json()["error"] == "invitation_not_current"
    assert Invitation.objects.filter(person__email=email).count() == 2
    assert Browser().activate(*link_parts(renewed.json()["activation_url"]))[0].status_code == 200


def test_an_invite_form_sent_late_or_again_does_not_undo_the_link_given_since(cast):
    """The first sending had no answer, the rights were corrected and sent, and then the first sending arrived (or
    was sent again): it made a third link with the first rights and ended the corrected one."""
    email = world.unique_email("late-form")
    opened = invite_form_moment(cast)
    broad = ("documents", "messages", "payroll")
    first = send_invite_form(cast, email, broad, opened)
    assert first.status_code == 201, first.content
    # The answer came: the form now carries the moment of the link it made, and a deliberate correction goes through.
    corrected = send_invite_form(cast, email, ("documents",), first.json()["seen"])
    assert corrected.status_code == 201, corrected.content
    link = link_parts(corrected.json()["activation_url"])
    for late in (opened, first.json()["seen"], "not a moment", "2026-11-23T10:00:00"):
        refused = send_invite_form(cast, email, broad, late)
        assert refused.status_code == 409, refused.content
        assert refused.json()["error"] == "invitation_changed_since"
    assert Invitation.objects.filter(person__email=email).count() == 2
    assert Invitation.objects.get(id=link[0]).revoked_at is None
    assert Browser().activate(*link)[0].status_code == 200
    with tenant_context(cast.A.id):
        assert Membership.objects.get(person__email=email).rights == ["documents"]


def test_an_invite_form_whose_answer_was_lost_is_refused_when_sent_again(cast):
    email = world.unique_email("sent-twice")
    opened = invite_form_moment(cast)
    first = send_invite_form(cast, email, ("documents",), opened)
    again = send_invite_form(cast, email, ("documents",), opened)
    assert first.status_code == 201 and again.status_code == 409, again.content
    assert "Ανοίξτε ξανά τη σελίδα" in again.json()["message"]
    assert Invitation.objects.get(id=first.json()["invitation_id"]).revoked_at is None
    # Someone else's link, made since the page was opened, does not stand in the way of this person's first one.
    other = send_invite_form(cast, world.unique_email("another"), ("documents",), opened)
    assert other.status_code == 201, other.content


def test_older_invite_form_can_start_but_cannot_replace_a_pending_grant(cast):
    office = cast.client("admin")
    url = cast.page(cast.A, "people/invite/")
    fields = {"email": world.unique_email("older-page"), "role": "helper", "rights": "documents"}
    first = office.post(url, fields, headers=JSON)
    assert first.status_code == 201
    again = office.post(url, fields, headers=JSON)
    assert again.status_code == 409 and again.json()["error"] == "invitation_changed_since"
    assert Invitation.objects.get(id=first.json()["invitation_id"]).revoked_at is None
    assert Invitation.objects.filter(person__email=fields["email"]).count() == 1
