"""KEY-07: a new key that reads the clients' messages and files is not also both long-lived and usable from anywhere.
It lasts 30 days, or it names the office's own addresses; every other key is made as before, and a key made before the
rule works until it expires (apps/businesses/assistant.py check_reach). Synthetic data."""

from datetime import timedelta
import pytest
from django.core.management import call_command
from django.test import Client
from django.utils import timezone
from apps.accounts.models import ServiceCredential
from apps.businesses import assistant
from apps.businesses.assistant import CONTENT_SCOPES, LIFETIMES, SCOPES, SHORTEST_LIFETIME, issue_key
from apps.businesses.models import FirmStaff, OfficeKey
from core.errors import DomainError
from tests.support.ceremony import JSON
from tests.support.world import AFM, random_ip

EVERY = sorted(SCOPES)
NARROW = sorted(set(SCOPES) - CONTENT_SCOPES)
OFFICE = "203.0.113.7, 198.51.100.0/24"


def made(cast, scopes, days, networks=""):
    return issue_key(cast.admin, cast.devices["admin"], "SYNTHETIC automation", scopes, days, networks)


def form(cast, **fields):
    """«Ρυθμίσεις γραφείου» → «Κλειδιά»: what the page's form, or a script with the administrator's session, sends."""
    return cast.client("admin").post(
        "/office/keys/", {"name": "SYNTHETIC key", **fields}, content_type="application/json", headers=JSON
    )


def reads_content(secret, ip=None):
    return Client(REMOTE_ADDR=ip or random_ip(), HTTP_AUTHORIZATION="Bearer " + secret).get(
        f"/api/office/clients/{AFM['A']}/messages/"
    )


def test_which_scopes_read_the_clients_content_is_decided_for_every_scope():
    """A new scope is put on one side or the other here, with the code that reads under it in view. Today only
    content:read serves messages and files (core/office_api.py: client_messages, the file list and a file)."""
    not_content = {
        "clients:read",
        "numbers:write",
        "obligations:write",
        "messages:write",
        "files:write",
        "requests:write",
        "activity:read",
    }
    assert CONTENT_SCOPES == {"content:read"} and CONTENT_SCOPES | not_content == set(SCOPES)
    assert SHORTEST_LIFETIME == 30 == min(LIFETIMES)
    from core.http import ENDPOINTS

    serving = {
        name
        for name, entry in ENDPOINTS.items()
        if entry["scope"] == "office_key"
        and CONTENT_SCOPES
        & set(
            entry["permission"].values() if isinstance(entry["permission"], dict) else [entry["permission"]]
        )
    }
    assert serving == {"office_api_messages_read", "office_api_files", "office_api_file"}


@pytest.mark.parametrize("days", [90, 365, "90", "365"])
@pytest.mark.parametrize(
    "scopes",
    [EVERY, ["content:read"], ["clients:read", "content:read"]],
    ids=["every scope", "content alone", "content with the list"],
)
def test_a_key_that_reads_content_from_anywhere_is_not_made_for_longer_than_30_days(cast, scopes, days):
    with pytest.raises(DomainError) as refused:
        made(cast, scopes, days)
    assert refused.value.code == "key_too_broad" and refused.value.status == 400
    assert (
        "30 ημέρες" in refused.value.message and "«Μόνο από αυτές τις διευθύνσεις»" in refused.value.message
    )
    assert not OfficeKey.objects.filter(firm=cast.firm).exists()
    assert not FirmStaff.objects.filter(
        firm=cast.firm, person__agent=True
    ).exists()  # nor the assistant with it


def test_the_page_refuses_it_in_greek_and_says_what_to_choose(cast):
    for fields in (
        {"scopes": EVERY, "days": "90"},
        {"scopes": EVERY, "days": 365},  # with no lifetime given the form makes a 30-day key (below)
        {"scopes": ["content:read"], "days": "365", "networks": ""},
    ):
        answer = form(cast, **fields)
        assert answer.status_code == 400 and answer.json()["error"] == "key_too_broad", answer.content
        assert answer.json()["message"] == assistant.TOO_BROAD and "secret" not in answer.json()
    assert not OfficeKey.objects.filter(firm=cast.firm).exists()
    page = cast.client("admin").get("/office/settings/").content.decode()
    assert (
        "Ένα κλειδί που διαβάζει τα μηνύματα και τα αρχεία των πελατών ισχύει έως 30 ημέρες" in page
    )  # said before
    # The two ways it is made: 30 days from anywhere, or longer from the office's addresses.
    assert form(cast, scopes=EVERY).status_code == 201  # as the form opens: 30 days
    short = form(cast, scopes=EVERY, days="30")
    assert short.status_code == 201, short.content
    fenced = form(cast, scopes=EVERY, days="365", networks=OFFICE)
    assert fenced.status_code == 201, fenced.content
    assert reads_content(short.json()["secret"]).status_code == 200
    assert reads_content(fenced.json()["secret"], ip="198.51.100.9").status_code == 200
    assert reads_content(fenced.json()["secret"]).status_code == 403  # and only from there


@pytest.mark.parametrize("days", LIFETIMES)
def test_a_key_that_reads_content_is_made_for_any_lifetime_with_the_offices_addresses(cast, days):
    item, _secret, _given = made(cast, EVERY, days, OFFICE)
    assert item.networks == ["198.51.100.0/24", "203.0.113.7/32"]
    assert timedelta(days=days - 1) < item.expires_at - timezone.now() <= timedelta(days=days)


@pytest.mark.parametrize(
    "networks",
    [
        "0.0.0.0/0",
        "::/0",
        "203.0.113.7, 0.0.0.0/1",
        "10.0.0.0/8",
        "2001:db8::/32",
        "::ffff:0:0/96",  # every IPv4 address, written as IPv6
        "::/48",
        "203.0.113.7, ::ffff:c000:0/104",
        "64:ff9b::/96",
    ],
)
def test_an_address_list_that_fences_nothing_does_not_count(cast, networks):
    with pytest.raises(DomainError) as refused:
        made(cast, EVERY, 90, networks)
    assert refused.value.code == "key_too_broad" and refused.value.message == assistant.TOO_WIDE
    assert not OfficeKey.objects.filter(firm=cast.firm).exists()
    assert made(cast, EVERY, 30, networks)[0].networks  # short-lived, it may name what it likes, as before
    assert made(cast, NARROW, 365, networks)[0].networks  # and so may a key that reads no content


@pytest.mark.parametrize("networks", ["10.20.0.0/16", "2001:db8:1::/48", "203.0.113.7"])
def test_an_offices_own_range_counts(cast, networks):
    assert made(cast, EVERY, 365, networks)[0].networks


@pytest.mark.parametrize("days", LIFETIMES)
@pytest.mark.parametrize("networks", ["", OFFICE])
def test_a_key_that_reads_no_content_is_made_as_before(cast, days, networks):
    item, secret, _given = made(cast, NARROW, days, networks)
    assert item.scopes == NARROW and timedelta(days=days - 1) < item.expires_at - timezone.now() <= timedelta(
        days=days
    )
    answer = Client(REMOTE_ADDR="203.0.113.7", HTTP_AUTHORIZATION="Bearer " + secret).get(
        "/api/office/clients/"
    )
    assert answer.status_code == 200
    by_form = form(cast, scopes=NARROW, days=str(days), networks=networks)
    assert by_form.status_code == 201, by_form.content
    assert form(cast, scopes=["clients:read"]).status_code == 201  # no lifetime given: the default, 30 days
    assert OfficeKey.objects.filter(firm=cast.firm).order_by(
        "-created_at"
    ).first().expires_at > timezone.now() + timedelta(days=29)


def test_a_key_made_before_the_rule_works_until_it_expires(cast):
    """No key is revoked by the rule: one that reads content, for a year, from anywhere, made when that was allowed."""
    item, secret, _given = made(cast, EVERY, 30)
    OfficeKey.objects.filter(id=item.id).update(expires_at=timezone.now() + timedelta(days=364))
    assert reads_content(secret).status_code == 200
    whoami = Client(REMOTE_ADDR=random_ip(), HTTP_AUTHORIZATION="Bearer " + secret).get("/api/office/").json()
    assert whoami["scopes"] == EVERY and whoami["networks"] == []
    listed = cast.client("admin").get("/office/settings/").content.decode()
    assert (
        "SYNTHETIC automation" in listed and "Ανάκληση" in listed
    )  # still shown, and the office may revoke it
    OfficeKey.objects.filter(id=item.id).update(expires_at=timezone.now() - timedelta(seconds=1))
    assert reads_content(secret).status_code == 401  # and it ends when it expires, as any key


def test_a_service_credential_from_the_host_never_outlives_the_shortest_lifetime(cast, tmp_path):
    """The other way a key is made: `issue_service_key` on the application host. It has no lifetime to choose and
    names its clients one by one; whatever it may read, it ends within the 30 days."""
    for number, scopes in enumerate(
        (["worker:claim"], ["publish:write", "publish:auto"], ["numbers:write", "obligations:write"])
    ):
        before = set(ServiceCredential.objects.values_list("id", flat=True))
        call_command(
            "issue_service_key",
            "--business",
            str(cast.A.id),
            *[part for scope in scopes for part in ("--scope", scope)],
            "--out",
            str(tmp_path / f"key-{number}.json"),
            "--label",
            "SYNTHETIC service",
        )
        new = ServiceCredential.objects.exclude(id__in=before).get()
        assert new.expires_at - timezone.now() <= timedelta(days=SHORTEST_LIFETIME)
    parser = (
        __import__("apps.accounts.management.commands.issue_service_key", fromlist=["Command"])
        .Command()
        .create_parser("manage.py", "issue_service_key")
    )
    assert not {"--days", "--expires", "--lifetime"} & {
        flag for action in parser._actions for flag in action.option_strings
    }
