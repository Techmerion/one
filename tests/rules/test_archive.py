"""ARCHIVE-01..03: the office archive's routes. A key with `relay:archive` alone, for the businesses it names,
on the private listener only, lists what the archive still needs, fetches each item's exact envelope (and a file's own
bytes, decrypted) and acknowledges it by the envelope's SHA-256. Only that acknowledgement lets the 30 days purge an
item (apps/relay/services.py). The office's tool that uses them: tests/rules/test_office_archive.py."""

import hashlib
import json
import uuid
from datetime import timedelta
import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import Client
from django.utils import timezone
from apps.accounts.models import ServiceCredential
from apps.audit.models import AuditEvent
from apps.audit.services import lock_audit_chain
from apps.documents.models import Document
from apps.messaging.models import InternalNote, Message
from apps.relay.models import Delivery
from apps.relay.services import purge
from core.http import NOT_DONE
from core.runtime import encrypt_text
from core.tenancy import tenant_context
from tests.rules.test_relay import client_items, rows
from tests.support import world
from tests.support.acts import flags, send
from tests.support.content import stored
from tests.support.routes import SERVICE_ROUTES, fill, method

PRIVATE = "127.0.0.1"  # inside PRIVATE_WORKER_NETWORKS, with no edge in between: the private listener's side


def call(cast, path="", token=None, business=None, ip=PRIVATE, post=None, **headers):
    """One request of the archive's key to internal/archive/<path>; `post` is an acknowledgement's JSON body.
    `token=False`: no key at all."""
    client = Client(REMOTE_ADDR=ip)
    url = cast.page(business or cast.A, "internal/archive/" + path)
    auth = {**({} if token is False else world.worker_headers(token or cast.archive_token)), **headers}
    if post is None:
        return client.get(url, headers=auth)
    return client.post(url, post, content_type="application/json", headers=auth)


def listed(cast, **kw):
    response = call(cast, **kw)
    assert response.status_code == 200, response.content
    return response.json()["items"]


def deliveries(cast, business=None):
    with tenant_context((business or cast.A).id):
        return {(d.kind, str(d.item_id)): d.sha256 for d in Delivery.objects.filter(device__isnull=True)}


def gone(cast, kind, item_id):
    """The item's 30 days ended: its content left, the tombstone stays."""
    with tenant_context(cast.A.id):
        lock_audit_chain()
        purge(kind, rows(cast, [(kind, item_id)])[item_id], "thirty_days")


def transcript(cast, document_id, text="SYNTHETIC transcript"):
    """A recording's transcript arrives, as the transcribe job leaves it: its envelope changes and it is offered
    again."""
    with tenant_context(cast.A.id):
        Document.objects.filter(id=document_id).update(
            text_enc=encrypt_text(text, "document-text", cast.A.id, document_id), relay_from=timezone.now()
        )


def events(cast, name):
    with tenant_context(cast.A.id):
        return list(AuditEvent.objects.filter(event=name).order_by("sequence"))


# ARCHIVE-02, ARCHIVE-03: list, fetch, acknowledge ----------------------------------------------------------------


def test_the_archive_lists_fetches_and_acknowledges_every_offered_item(cast):
    items = client_items(cast)
    offered = listed(cast)
    # Oldest first, every kind; two stored at the same moment come in the order of their ids, as the listing says.
    made = rows(cast, items)
    items.sort(key=lambda item: (made[item[1]].created_at, str(item[1])))
    assert [(entry["kind"], uuid.UUID(entry["id"])) for entry in offered] == items
    for entry in offered:
        fetched = call(cast, f"{entry['kind']}/{entry['id']}/")
        assert fetched.status_code == 200 and fetched["Content-Type"].startswith("application/json")
        digest = hashlib.sha256(fetched.content).hexdigest()
        assert digest == fetched["X-Envelope-SHA256"] == entry["sha256"]  # the bytes are what the hash names
        body = json.loads(fetched.content)
        assert (body["kind"], body["id"], body["business_id"]) == (entry["kind"], entry["id"], str(cast.A.id))
        if entry["kind"] == "file":
            raw = call(cast, f"file/{entry['id']}/bytes/")
            assert raw.status_code == 200 and raw["Content-Type"] == "application/octet-stream"
            # decrypted: the envelope the archive acknowledges names exactly these bytes
            assert hashlib.sha256(raw.content).hexdigest() == body["sha256"] == raw["X-Techmerion-Sha256"]
            assert len(raw.content) == body["size"] == entry["size"]
        assert (entry["kind"], entry["id"]) not in deliveries(cast)  # reading it stored nothing
        done = call(cast, f"{entry['kind']}/{entry['id']}/ack/", post={"sha256": digest})
        assert done.status_code == 200 and done.json() == {"archived": True}
        assert deliveries(cast)[(entry["kind"], entry["id"])] == digest
    assert listed(cast) == []
    # every read and every acknowledgement is in the client's audit trail, with the key that made it
    read, kept = events(cast, "relay.fetched"), events(cast, "relay.archived")
    assert len(read) == 5 and len(kept) == 3  # three envelopes and two files' bytes
    assert {e.metadata["service_credential_id"] for e in read + kept} == {str(cast.archive.id)}
    assert {e.actor_kind for e in read + kept} == {"service"} and not any("text" in e.metadata for e in read)


def test_a_fetch_alone_never_counts_as_the_archives_copy(cast):
    """V2-02's other half: a started download is not a stored copy. Only the acknowledgement records one."""
    items = client_items(cast)
    for kind, item_id in items:
        assert call(cast, f"{kind}/{item_id}/").status_code == 200
    assert call(cast, f"file/{items[0][1]}/bytes/").status_code == 200
    assert deliveries(cast) == {} and len(listed(cast)) == 3


def test_an_acknowledgement_given_again_is_answered_and_recorded_once(cast):
    """The answer to an acknowledgement is lost on the way back and the office's tool gives it again: the server says
    yes again, and the client's audit trail holds one acceptance of that copy. A changed envelope is a new one."""
    kind, voice = client_items(cast)[1]
    digest = call(cast, f"file/{voice}/").headers["X-Envelope-SHA256"]
    for _try in range(3):
        done = call(cast, f"file/{voice}/ack/", post={"sha256": digest})
        assert done.status_code == 200 and done.json() == {"archived": True}
    assert deliveries(cast) == {("file", str(voice)): digest}
    assert [e.object_id for e in events(cast, "relay.archived")] == [str(voice)]
    transcript(cast, voice)  # the envelope changes: its acknowledgement is another acceptance
    new = next(entry["sha256"] for entry in listed(cast) if entry["id"] == str(voice))
    assert call(cast, f"file/{voice}/ack/", post={"sha256": new}).status_code == 200
    assert call(cast, f"file/{voice}/ack/", post={"sha256": new}).status_code == 200
    assert deliveries(cast) == {("file", str(voice)): new}
    assert [e.metadata["sha256"] for e in events(cast, "relay.archived")] == [digest, new]


def test_only_the_current_envelopes_exact_hash_is_acknowledged(cast):
    items = client_items(cast)
    kind, voice = items[1]
    old = call(cast, f"file/{voice}/").headers["X-Envelope-SHA256"]
    for wrong in ("0" * 64, old.upper(), old[:-1], "", None, [old], {"sha256": old}):
        refused = call(cast, f"file/{voice}/ack/", post={"sha256": wrong})
        assert refused.status_code == 409 and refused.json()["error"] == "envelope_changed", wrong
    assert call(cast, f"file/{voice}/ack/", post={}).status_code == 409
    assert deliveries(cast) == {}
    transcript(cast, voice)  # the envelope changed after the archive read it
    stale = call(cast, f"file/{voice}/ack/", post={"sha256": old})
    assert stale.status_code == 409 and deliveries(cast) == {}
    new = next(entry["sha256"] for entry in listed(cast) if entry["id"] == str(voice))
    assert new != old and "SYNTHETIC transcript" in call(cast, f"file/{voice}/").content.decode()
    assert call(cast, f"file/{voice}/ack/", post={"sha256": new}).status_code == 200
    assert str(voice) not in {entry["id"] for entry in listed(cast)}
    transcript(
        cast, voice, "SYNTHETIC corrected transcript"
    )  # and offered again when it changes after the copy
    assert str(voice) in {entry["id"] for entry in listed(cast)}


def test_an_item_that_left_answers_gone_on_every_route(cast):
    items = client_items(cast)
    kind, sent = items[0]
    digest = call(cast, f"file/{sent}/").headers["X-Envelope-SHA256"]
    gone(cast, "file", sent)
    gone(cast, "message", items[2][1])
    for response in (
        call(cast, f"file/{sent}/"),
        call(cast, f"file/{sent}/bytes/"),
        call(cast, f"file/{sent}/ack/", post={"sha256": digest}),
        call(cast, f"message/{items[2][1]}/"),
        call(cast, f"message/{items[2][1]}/ack/", post={"sha256": digest}),
    ):
        assert response.status_code == 410 and response.json()["error"] == "item_gone"
        assert b"SYNTHETIC" not in response.content
    assert [entry["id"] for entry in listed(cast)] == [str(items[1][1])] and deliveries(cast) == {}


def test_a_file_that_leaves_while_its_bytes_are_read_is_not_served(cast, monkeypatch):
    """The release gate: the file is read again under the lock after the storage read."""
    from apps.documents import storage

    items = client_items(cast)
    read = storage.read_object

    def slow(document):
        raw = read(document)
        gone(cast, "file", document.id)
        return raw

    monkeypatch.setattr(storage, "read_object", slow)
    response = call(cast, f"file/{items[0][1]}/bytes/")
    assert response.status_code == 410 and b"SYNTHETIC" not in response.content
    assert not [e for e in events(cast, "relay.fetched") if e.metadata.get("bytes")]


def test_what_is_not_offered_is_not_served(cast):
    """An office file not yet published, a file still in quarantine, an unknown id and an unknown kind: 404."""
    draft = stored(cast.A, "SYNTHETIC-draft.txt", source="staff", published=False)
    quarantined = stored(cast.A, "SYNTHETIC-new.txt", source="client", scan_state="pending")
    for document in (draft, quarantined):
        assert call(cast, f"file/{document.id}/").status_code == 404
        assert call(cast, f"file/{document.id}/bytes/").status_code == 404
        assert call(cast, f"file/{document.id}/ack/", post={"sha256": "0" * 64}).status_code == 404
    assert call(cast, f"file/{uuid.uuid4()}/").status_code == 404
    assert call(cast, f"device/{draft.id}/").status_code == 404
    assert call(cast, f"device/{draft.id}/ack/", post={"sha256": "0" * 64}).status_code == 404
    assert listed(cast) == []


def test_a_web_page_is_given_to_the_archive_as_any_file(cast):
    """The archive stores and never renders: a client's HTML file must be held too, or it would never leave."""
    page = stored(
        cast.A,
        "SYNTHETIC-page.html",
        b"<!doctype html><title>SYNTHETIC</title><p>SYNTHETIC page</p>",
        source="client",
        uploaded_by=cast.owner_a,
    )
    raw = call(cast, f"file/{page.id}/bytes/")
    assert raw.status_code == 200 and raw["Content-Type"] == "application/octet-stream"
    assert raw["Content-Disposition"] == "attachment" and raw["X-Content-Type-Options"] == "nosniff"


def test_the_listing_pages_oldest_first_and_refuses_a_cursor_it_does_not_know(cast):
    question = send(cast, "owner_a", "SYNTHETIC question")
    with tenant_context(cast.A.id):
        message = Message.objects.get(id=question)
        for number in range(103):
            note = InternalNote(message=message, author=cast.admin)
            note.business_id = cast.A.id
            note.body_enc = encrypt_text(f"SYNTHETIC note {number}", "internal-note", cast.A.id, note.id)
            note.save()
    first = call(cast).json()
    assert len(first["items"]) == 100 and first["more"] is True
    second = call(cast, f"?after={first['items'][-1]['id']}").json()
    assert len(second["items"]) == 4 and second["more"] is False
    ids = [entry["id"] for entry in first["items"] + second["items"]]
    assert len(set(ids)) == 104 and ids[0] == question
    beyond = call(cast, f"?after={second['items'][-1]['id']}")  # past the end: an empty page, not an error
    assert beyond.status_code == 200 and beyond.json() == {"items": [], "more": False}
    for cursor in (str(uuid.uuid4()), "not-an-id", str(cast.A.id)):
        refused = call(cast, f"?after={cursor}")
        assert refused.status_code == 400 and refused.json()["error"] == "invalid_cursor", cursor


def test_an_acknowledgement_larger_than_a_hash_is_refused_unread(cast):
    items = client_items(cast)
    kind, item_id = items[2]
    digest = call(cast, f"message/{item_id}/").headers["X-Envelope-SHA256"]
    huge = call(cast, f"message/{item_id}/ack/", post={"sha256": digest, "padding": "x" * 300})
    assert huge.status_code == 413 and huge.json()["error"] == "request_too_large"
    assert deliveries(cast) == {}
    assert call(cast, f"message/{item_id}/ack/", post={"sha256": digest}).status_code == 200


def test_each_route_takes_only_its_own_method(cast):
    items = client_items(cast)
    assert call(cast, post={}).status_code == 405
    assert call(cast, f"message/{items[2][1]}/", post={}).status_code == 405
    assert call(cast, f"file/{items[0][1]}/bytes/", post={}).status_code == 405
    assert call(cast, f"message/{items[2][1]}/ack/").status_code == 405


# ARCHIVE-01: who opens the archive's routes ----------------------------------------------------------------------


def routes(cast, items):
    """Every archive route on real items, as (path, acknowledgement body or None)."""
    digest = call(cast, f"message/{items[2][1]}/").headers["X-Envelope-SHA256"]
    return [
        ("", None),
        (f"message/{items[2][1]}/", None),
        (f"file/{items[0][1]}/", None),
        (f"file/{items[0][1]}/bytes/", None),
        (f"message/{items[2][1]}/ack/", {"sha256": digest}),
    ]


def test_no_other_key_opens_the_archive(cast):
    from apps.businesses.assistant import SCOPES, issue_key

    items = client_items(cast)
    office_key = issue_key(cast.admin, cast.devices["admin"], "SYNTHETIC automation", sorted(SCOPES), 30, "")[
        1
    ]
    everything, _token = world.service_key(
        [cast.A.id], ["publish:write", "publish:auto", "worker:claim", "numbers:write", "obligations:write"]
    )
    for path, body in routes(cast, items):
        for token in (
            cast.publisher_token,
            cast.worker_token,
            cast.mydata_token,
            cast.calendar_token,
            _token,
            office_key,
            "synthetic-unknown-token",
            False,
        ):
            response = call(cast, path, token=token, post=body)
            # one answer for every refused key; a refusal without words of its own carries the
            # page's general sentence in `message`, never its code (core.http.failure)
            assert response.status_code == 401 and response.json() == {
                "error": "service_auth_required",
                "message": NOT_DONE,
            }, (path, response.content)
    assert deliveries(cast) == {} and events(cast, "relay.fetched")[1:] == []  # only routes() own read


OTHERS = [(route, name) for route, name in SERVICE_ROUTES if not name.startswith("archive_")]


@pytest.mark.parametrize("route,name", OTHERS, ids=[n for _r, n in OTHERS])
def test_the_archives_key_opens_nothing_else(cast, route, name):
    response = Client(REMOTE_ADDR=PRIVATE).generic(
        method(name), cast.page(cast.A, fill(route)), headers=world.worker_headers(cast.archive_token)
    )
    assert response.status_code == 401 and response.json()["error"] == "service_auth_required"


def test_the_archives_key_opens_no_page_and_no_office_api(cast):
    client = Client(REMOTE_ADDR=PRIVATE, HTTP_AUTHORIZATION="Bearer " + cast.archive_token)
    assert client.get("/api/office/").status_code == 401
    assert client.get("/api/office/clients/").status_code == 401
    assert (
        client.get(cast.page(cast.A, "messages/"), headers={"accept": "application/json"}).status_code == 401
    )
    assert client.get("/internal/worker/businesses/").status_code == 401


def test_the_archive_scope_is_issued_alone(cast, tmp_path):
    out = tmp_path / "archive.json"
    for extra in ("publish:write", "worker:claim", "numbers:write", "obligations:write", "publish:auto"):
        with pytest.raises(CommandError, match="issued alone"):
            call_command(
                "issue_service_key",
                "--business",
                str(cast.A.id),
                "--scope",
                "relay:archive",
                "--scope",
                extra,
                "--out",
                str(out),
                "--label",
                "SYNTHETIC archive",
            )
    with pytest.raises(CommandError, match="Only a worker:claim credential may follow a firm"):
        call_command(
            "issue_service_key",
            "--business",
            str(cast.A.id),
            "--scope",
            "relay:archive",
            "--follow-firm",
            str(cast.firm.id),
            "--out",
            str(out),
            "--label",
            "SYNTHETIC archive",
        )
    assert not out.exists()
    before = set(ServiceCredential.objects.values_list("id", flat=True))
    call_command(
        "issue_service_key",
        "--business",
        str(cast.A.id),
        "--scope",
        "relay:archive",
        "--out",
        str(out),
        "--label",
        "SYNTHETIC archive",
    )
    data = json.loads(out.read_text(encoding="utf-8"))
    made = ServiceCredential.objects.exclude(id__in=before).get()
    assert data["scopes"] == made.scopes == ["relay:archive"] and made.business_ids == [str(cast.A.id)]
    assert made.follows_firm is None and data["token"] not in json.dumps(made.scopes) + made.token_hash
    client_items(cast)
    assert len(listed(cast, token=data["token"])) == 3  # and it opens the archive
    # No other key of this cast's businesses or offices carries the scope. Keys of other casts are other offices'
    # keys: the race tests leave their casts committed in the test database (tests/races/conftest.py), each with an
    # archive key of its own, and they run after this test only on a database nobody has used before.
    here = {str(business.id) for business in (cast.A, cast.B, cast.C)}
    offices = {cast.firm.id, cast.firm2.id}
    assert not [
        c
        for c in ServiceCredential.objects.exclude(id__in=[made.id, cast.archive.id])
        if "relay:archive" in c.scopes and (here & set(c.business_ids) or c.follows_firm in offices)
    ]


def test_a_key_reads_only_the_businesses_it_names(cast):
    items = client_items(cast)
    elsewhere = stored(
        cast.B, "SYNTHETIC-beta.txt", b"SYNTHETIC beta file", source="client", uploaded_by=cast.owner_b
    )
    digest = call(cast, f"file/{items[0][1]}/").headers["X-Envelope-SHA256"]
    for path, body in routes(cast, items):  # the key for A at B's address
        assert call(cast, path, business=cast.B, post=body).status_code == 404
    # B's item asked for at A's address: row security hides it, as if it did not exist
    assert call(cast, f"file/{elsewhere.id}/").status_code == 404
    assert call(cast, f"file/{elsewhere.id}/bytes/").status_code == 404
    assert call(cast, f"file/{elsewhere.id}/ack/", post={"sha256": digest}).status_code == 404
    assert call(cast, f"?after={elsewhere.id}").status_code == 400
    assert str(elsewhere.id) not in {entry["id"] for entry in listed(cast)}
    both, token = world.service_key([cast.A.id, cast.B.id], ["relay:archive"])
    assert [entry["id"] for entry in listed(cast, token=token, business=cast.B)] == [str(elsewhere.id)]
    assert deliveries(cast, cast.B) == {}


def test_the_archive_answers_only_on_the_private_listener(cast, settings):
    """As the worker's routes (DEVICE-07): behind the edge the private listener and an allowed address, both; a public
    request with the right key is refused before the key is looked at."""
    items = client_items(cast)
    paths = routes(cast, items)
    settings.TRUSTED_PROXY_NETWORKS = ["10.250.0.0/16"]

    def through(ip, listener, real="127.0.0.1"):
        return [
            call(
                cast, path, ip=ip, post=body, **{"x-real-ip": real, "x-techmerion-listener": listener}
            ).status_code
            for path, body in paths
        ]

    assert through("10.250.0.2", "public") == [403] * 5  # the public edge, whatever address it reports
    assert through("203.0.113.5", "private") == [403] * 5  # an outsider forging the edge's headers
    assert (
        through("10.250.0.2", "private", real="198.51.100.7") == [403] * 5
    )  # private listener, address not allowed
    assert deliveries(cast) == {}
    assert through("10.250.0.2", "private") == [200] * 5
    settings.TRUSTED_PROXY_NETWORKS = []
    refused = call(cast, ip="198.51.100.7")  # no edge: a direct caller outside the allowed networks
    assert refused.status_code == 403 and refused.json()["error"] == "private_worker_network_required"
    assert call(cast, ip="198.51.100.7", token="synthetic-unknown-token").status_code == 403  # before the key


def test_a_revoked_or_expired_key_opens_nothing(cast):
    items = client_items(cast)
    paths = routes(cast, items)
    ServiceCredential.objects.filter(id=cast.archive.id).update(
        expires_at=timezone.now() - timedelta(seconds=1)
    )
    assert [call(cast, path, post=body).status_code for path, body in paths] == [401] * 5
    ServiceCredential.objects.filter(id=cast.archive.id).update(
        expires_at=timezone.now() + timedelta(hours=1), revoked_at=timezone.now()
    )
    assert [call(cast, path, post=body).status_code for path, body in paths] == [401] * 5
    assert deliveries(cast) == {}


def test_a_key_revoked_while_an_item_is_read_takes_nothing(cast, monkeypatch):
    """KEY-01 for the archive: the key is read again when the call or the phase ends."""
    from apps.documents import storage
    from apps.relay import services

    items = client_items(cast)
    read, build = storage.read_object, services.envelope

    def revoke():
        ServiceCredential.objects.filter(id=cast.archive.id).update(revoked_at=timezone.now())

    def slow_read(document):
        raw = read(document)
        revoke()
        return raw

    def slow_envelope(kind, row):
        built = build(kind, row)
        revoke()
        return built

    monkeypatch.setattr(storage, "read_object", slow_read)
    response = call(cast, f"file/{items[0][1]}/bytes/")
    assert response.status_code == 401 and b"SYNTHETIC" not in response.content
    ServiceCredential.objects.filter(id=cast.archive.id).update(revoked_at=None)
    monkeypatch.setattr(storage, "read_object", read)
    monkeypatch.setattr(services, "envelope", slow_envelope)
    for path in (f"message/{items[2][1]}/", ""):
        response = call(cast, path)
        assert response.status_code == 401 and b"SYNTHETIC" not in response.content, path
        ServiceCredential.objects.filter(id=cast.archive.id).update(revoked_at=None)
    assert deliveries(cast) == {}


def test_paused_downloads_and_read_only_stop_the_archive(cast):
    """An incident's switches stop the one key that reads everything; nothing leaves the server meanwhile, since
    nothing is acknowledged."""
    items = client_items(cast)
    paths = routes(cast, items)
    flags(cast, downloads_paused=True)
    codes = {path: call(cast, path, post=body) for path, body in paths}
    assert [codes[path].status_code for path, _body in paths] == [200, 423, 423, 423, 200]
    assert codes[paths[1][0]].json()["error"] == "downloads_paused"
    flags(cast, downloads_paused=False, read_only=True)
    refused = [call(cast, path, post=body) for path, body in paths]
    assert [r.status_code for r in refused] == [423] * 5 and {r.json()["error"] for r in refused} == {
        "read_only"
    }


def test_archive_acknowledgement_marks_client_file_received_by_office(cast):
    """Once the office archive acknowledges a client's clean file, the client sees
    «Το παρέλαβε το γραφείο» while the file's archive envelope stays unchanged."""
    from apps.documents.models import Document
    from apps.relay.services import envelope

    items = client_items(cast)
    file_id = next(item_id for kind, item_id in items if kind == "file")
    with tenant_context(cast.A.id):
        doc = Document.objects.get(id=file_id)
        assert doc.source == "client" and not doc.office_accepted
        before_digest = envelope("file", doc)[1]
    assert (
        "Το παρέλαβε το γραφείο"
        not in cast.client("owner_a").get(cast.page(cast.A, "documents/?from=you")).content.decode()
    )
    ack = call(cast, f"file/{file_id}/ack/", post={"sha256": before_digest})
    assert ack.status_code == 200, ack.content
    with tenant_context(cast.A.id):
        doc = Document.objects.get(id=file_id)
        assert doc.office_accepted and doc.accepted_at is not None
        assert envelope("file", doc)[1] == before_digest
    assert (
        "Το παρέλαβε το γραφείο"
        in cast.client("owner_a").get(cast.page(cast.A, "documents/?from=you")).content.decode()
    )
