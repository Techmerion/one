"""Authorization must not borrow another tenant's lock or outlive completed key revocation."""

import threading

import pytest
from django.test import Client
from django.db import transaction
from django.utils import timezone

from apps.audit.services import lock_audit_chain
from apps.businesses.assistant import issue_key, revoke_key
from apps.businesses.models import OfficeKey
from apps.messaging.models import Message
from core.tenancy import tenant_context
from tests.support.acts import post
from tests.support.world import random_ip
from .conftest import Worker

pytestmark = pytest.mark.race


def make_key(cast):
    item, secret, _ = issue_key(cast.admin, cast.devices["admin"], "SYNTHETIC race", ["messages:write"], 90)
    return item, secret


def send(secret, business, reference):
    return Client(REMOTE_ADDR=random_ip(), HTTP_AUTHORIZATION="Bearer " + secret).post(
        "/api/office/messages/",
        {"items": [{"afm": business.afm, "key": reference, "body": "SYNTHETIC revocation boundary"}]},
        content_type="application/json",
    )


def test_a_nonmember_is_refused_without_waiting_on_the_target_business(cast):
    request = Worker(
        lambda: post(cast, "owner_a", "messages/send/", {"body": "SYNTHETIC must not land"}, business=cast.B)
    )
    with tenant_context(cast.B.id):
        lock_audit_chain()
        request.start()
        request.join(2)
        waited = request.is_alive()
    request.outcome()
    assert request.error is None, repr(request.error)
    assert request.result.status_code == 404
    assert not waited, "a nonmember waited for the other business's write lock"
    with tenant_context(cast.B.id):
        assert not Message.objects.exists()


def test_revocation_cannot_finish_while_an_admitted_key_write_can_still_commit(cast, monkeypatch):
    from apps.messaging import services

    item, secret = make_key(cast)
    reached, release = threading.Event(), threading.Event()
    real = services.post_message

    def paused(*args, **kwargs):
        message = real(*args, **kwargs)
        reached.set()
        assert release.wait(15), "test did not release the admitted write"
        return message

    monkeypatch.setattr(services, "post_message", paused)
    write = Worker(lambda: send(secret, cast.A, "synthetic-in-flight"))
    revoke = Worker(lambda: revoke_key(cast.admin, cast.devices["admin"], item.id))
    write.start()
    try:
        assert reached.wait(10), repr(write.error)
        revoke.start()
        revoke.settled()
        finished_early = not revoke.is_alive()
    finally:
        release.set()
        write.outcome()
        if revoke.ident is not None:
            revoke.outcome()
    assert write.error is None and revoke.error is None, (write.error, revoke.error)
    assert write.result.status_code == 200, write.result.content
    assert not finished_early, "revocation completed before the paused write committed"
    assert send(secret, cast.A, "synthetic-after-revoke").status_code == 401
    with tenant_context(cast.A.id):
        assert Message.objects.filter(client_reference="synthetic-in-flight").count() == 1
        assert not Message.objects.filter(client_reference="synthetic-after-revoke").exists()


def test_a_write_queued_behind_key_revocation_is_refused(cast):
    item, secret = make_key(cast)
    OfficeKey.objects.filter(id=item.id).update(last_used_at=timezone.now())
    write = Worker(lambda: send(secret, cast.A, "synthetic-queued"))
    with transaction.atomic():
        locked = OfficeKey.objects.select_for_update().get(id=item.id)
        write.start()
        write.settled()
        locked.revoked_at = timezone.now()
        locked.save(update_fields=["revoked_at"])
    write.outcome()
    assert write.error is None, repr(write.error)
    assert write.result.status_code in (401, 207)
    if write.result.status_code == 207:
        assert write.result.json()["results"][0]["error"] == "office_key_refused"
    with tenant_context(cast.A.id):
        assert not Message.objects.filter(client_reference="synthetic-queued").exists()


def test_a_key_write_does_not_serialize_other_keys_at_other_clients(cast, monkeypatch):
    from apps.messaging import services

    first, first_secret = make_key(cast)
    _second, second_secret = make_key(cast)
    reached, release = threading.Event(), threading.Event()
    real = services.post_message

    def paused(*args, **kwargs):
        message = real(*args, **kwargs)
        if message.business_id == cast.A.id:
            reached.set()
            assert release.wait(15)
        return message

    monkeypatch.setattr(services, "post_message", paused)
    write = Worker(lambda: send(first_secret, cast.A, "synthetic-first-key"))
    other = Worker(lambda: send(second_secret, cast.B, "synthetic-other-key"))
    revoke = Worker(lambda: revoke_key(cast.admin, cast.devices["admin"], first.id))
    write.start()
    try:
        assert reached.wait(10), repr(write.error)
        revoke.start()
        revoke.settled()
        other.start()
        other.join(5)
        independent = not other.is_alive()
    finally:
        release.set()
        write.outcome()
        if other.ident is not None:
            other.outcome()
        if revoke.ident is not None:
            revoke.outcome()
    assert write.error is None and other.error is None and revoke.error is None
    assert write.result.status_code == other.result.status_code == 200
    assert independent, "revoking one key blocked a different key at a different client"
