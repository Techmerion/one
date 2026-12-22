"""CRYPTO-06 and DEVICE-11: secrets can be replaced without locking anyone out. Stored token hashes rest on their own
pepper, so the Django secret is replaced and only sessions end; and the device key cookie stays as the activated
computers hold it. The data keys' own rotation (CRYPTO-05) is in test_rekey.py. Synthetic data."""

import hashlib
import hmac
import io
import json
import os
import re
import secrets
import subprocess
import sys
from pathlib import Path
import pytest
from django.conf import settings as django_settings
from django.core.management import call_command
from django.test import Client, RequestFactory
from core.crypto import token_digest
from tests.support.ceremony import Browser, device_link
from tests.support.world import random_ip


# CRYPTO-06: token hashes have their own pepper ---------------------------------------------------------------------


def started(**env):
    """What a fresh process reads from the environment: (the pepper is the Django secret, the pepper), or the error."""
    base = {k: v for k, v in os.environ.items() if k != "TOKEN_PEPPER"}
    shown = (
        "import django; django.setup(); from django.conf import settings as s; "
        "print(s.TOKEN_PEPPER == s.SECRET_KEY, s.TOKEN_PEPPER)"
    )
    run = subprocess.run(
        [sys.executable, "-c", shown],
        cwd=django_settings.BASE_DIR,
        env={**base, **env},
        capture_output=True,
        text=True,
        timeout=120,
    )
    return run.stdout.split() if run.returncode == 0 else run.stderr


def test_without_a_pepper_setting_token_hashes_are_what_they_always_were(settings):
    secret = "synthetic-" + secrets.token_hex(24)
    assert started(DJANGO_SECRET_KEY=secret) == ["True", secret]
    assert started(DJANGO_SECRET_KEY=secret, TOKEN_PEPPER="") == [
        "True",
        secret,
    ]  # an empty line in an env file
    # In this run too, and in the stored format: HMAC-SHA256 of purpose, a zero byte and the token, as hex.
    assert settings.TOKEN_PEPPER == settings.SECRET_KEY
    assert (
        token_digest(settings.TOKEN_PEPPER, "SYNTHETIC-token", "invite")
        == hmac.new(settings.SECRET_KEY.encode(), b"invite\0SYNTHETIC-token", hashlib.sha256).hexdigest()
    )


def test_a_pepper_setting_is_used_as_given_and_a_short_one_is_refused():
    secret, pepper = "synthetic-" + secrets.token_hex(24), "synthetic-" + secrets.token_hex(24)
    assert started(DJANGO_SECRET_KEY=secret, TOKEN_PEPPER=pepper) == ["False", pepper]
    assert "TOKEN_PEPPER is too short" in started(DJANGO_SECRET_KEY=secret, TOKEN_PEPPER="short")


def test_no_app_code_hashes_with_the_django_secret():
    """Every stored hash goes through settings.TOKEN_PEPPER; the Django secret is left to Django (sessions)."""
    root = Path(django_settings.BASE_DIR)
    compares = {
        "token_pepper.py"
    }  # says whether the two differ, and hashes with neither's name but the pepper
    found = [
        path.relative_to(root).as_posix()
        for folder in ("apps", "core", "tools", "config")
        for path in (root / folder).rglob("*.py")
        if path.name not in compares | {"settings.py"}
        and re.search(
            r"(?<![A-Z0-9_])SECRET_KEY\b",
            path.read_text(encoding="utf-8").replace("S3_SECRET_KEY", "").replace("DJANGO_SECRET_KEY", ""),
        )
    ]
    assert found == []
    command = (root / "apps/accounts/management/commands/token_pepper.py").read_text(encoding="utf-8")
    assert "token_digest(settings.SECRET_KEY" not in command


def replace_django_secret(settings, pepper=None):
    """How the two are separated: the pepper takes the Django secret of the day, then the Django
    secret is replaced. `pepper`: something else instead, which is the mistake the procedure avoids."""
    settings.TOKEN_PEPPER = pepper or settings.SECRET_KEY
    settings.SECRET_KEY = "synthetic-new-" + secrets.token_hex(24)


def service_call(token, scope="publish:write"):
    from core.http import service_credential

    request = RequestFactory().get("/", HTTP_AUTHORIZATION="Bearer " + token, REMOTE_ADDR=random_ip())
    return service_credential(request, scope)


def office_call(secret):
    return Client(REMOTE_ADDR=random_ip(), HTTP_AUTHORIZATION="Bearer " + secret).get("/api/office/")


def test_replacing_the_django_secret_ends_sessions_and_nothing_else(cast, settings):
    from apps.accounts.models import Device
    from apps.businesses.assistant import issue_key

    # Before: a computer activated with its PIN and signed in, an office key, a service credential, a link not yet
    # opened, and a member of staff's open session.
    browser = Browser()
    finished, pin = browser.activate(*device_link(cast, "owner_a"))
    assert finished.status_code == 200, finished.content
    device_key = browser.cookie("device_key")
    assert browser.get(cast.page(cast.A)).status_code == 200
    _item, office_secret, _given = issue_key(
        cast.admin, cast.devices["admin"], "SYNTHETIC automation", ["clients:read"], 90
    )
    waiting_link = device_link(cast, "rep")
    staff = cast.client("admin")
    assert staff.get(cast.page(cast.A)).status_code == 200 and office_call(office_secret).status_code == 200

    replace_django_secret(settings)

    # Sessions made under the old secret are over: each person signs in again, with the PIN they have.
    assert staff.get(cast.page(cast.A)).status_code in (302, 401)
    assert browser.get(cast.page(cast.A)).status_code in (302, 401)
    # The computer is still activated: the same device key, the same PIN, no new link.
    signed_in = browser.sign_in(pin)
    assert signed_in.status_code == 200, signed_in.content
    assert browser.cookie("device_key") == device_key and browser.get(cast.page(cast.A)).status_code == 200
    assert Device.objects.filter(id=device_key.partition(".")[0], revoked_at__isnull=True).exists()
    # The office's key, a service credential and the link that waited all still open.
    assert office_call(office_secret).status_code == 200
    assert service_call(cast.publisher_token).id == cast.publisher.id
    activated, _ = Browser().activate(*waiting_link)
    assert activated.status_code == 200, activated.content


def test_a_pepper_that_is_not_the_old_secret_would_refuse_every_key(cast, settings):
    """Why the pepper must take the old secret's value: the stored hashes were made with it."""
    from apps.businesses.assistant import issue_key
    from core.errors import DomainError

    browser = Browser()
    finished, pin = browser.activate(*device_link(cast, "owner_a"))
    assert finished.status_code == 200, finished.content
    _item, office_secret, _given = issue_key(
        cast.admin, cast.devices["admin"], "SYNTHETIC automation", ["clients:read"], 90
    )
    waiting_link = device_link(cast, "rep")
    old = settings.SECRET_KEY

    replace_django_secret(settings, pepper="synthetic-other-" + secrets.token_hex(24))

    assert browser.sign_in(pin).status_code == 401
    assert office_call(office_secret).status_code == 401
    with pytest.raises(DomainError):
        service_call(cast.publisher_token)
    assert Browser().start(*waiting_link).status_code == 400
    # Nothing was changed in the database: with the right pepper everything opens again.
    settings.TOKEN_PEPPER = old
    assert browser.sign_in(pin).status_code == 200 and office_call(office_secret).status_code == 200


def test_the_pepper_fingerprint_stays_the_same_through_the_separation(settings):
    def fingerprint():
        out = io.StringIO()
        call_command("token_pepper", stdout=out)
        return json.loads(out.getvalue())

    before = fingerprint()
    assert before["separate_from_django_secret"] is False and len(before["fingerprint"]) == 12
    replace_django_secret(settings)
    after = fingerprint()
    assert after == {"fingerprint": before["fingerprint"], "separate_from_django_secret": True}
    assert before["fingerprint"] not in (settings.TOKEN_PEPPER, settings.SECRET_KEY)
    settings.TOKEN_PEPPER = "synthetic-other-" + secrets.token_hex(24)
    assert fingerprint()["fingerprint"] != before["fingerprint"]


# DEVICE-11: the device key cookie stays as the activated computers hold it ----------------------------------------


def test_the_device_key_cookie_keeps_its_name_its_path_and_its_year(cast, settings):
    """The activated computers hold their device key under this name: sent under another, every one of them would need
    a new link. Sign-in routes only, never readable by a script, a year from each sign-in."""
    from apps.accounts import services

    assert services.DEVICE_KEY_COOKIE == "device_key"
    browser = Browser()
    finished, pin = browser.activate(*device_link(cast, "owner_a"))
    assert finished.status_code == 200, finished.content
    settings.SESSION_COOKIE_SECURE = True  # as in production, where the site is https only
    browser.forget_session()
    signed_in = browser.sign_in(pin)
    assert signed_in.status_code == 200, signed_in.content
    for answer in (finished, signed_in):  # set by the activation's last answer, sent again by every sign-in
        assert [name for name in answer.cookies if "device_key" in name] == ["device_key"]
        sent = answer.cookies["device_key"]
        assert (
            sent["path"] == "/auth/" and sent["httponly"] and sent["samesite"] == "Lax" and not sent["domain"]
        )
        assert int(sent["max-age"]) == 400 * 24 * 3600
    assert (
        signed_in.cookies["device_key"]["secure"] and not finished.cookies["device_key"]["secure"]
    )  # http in tests
    assert signed_in.cookies["device_key"].value == finished.cookies["device_key"].value
