"""CRYPTO-05: stored content moves from an old data key to the current one, item by item, each still opening only as
itself; a run that stops loses nothing; and the old key is let go only after a pass that opened everything and found
nothing left under it (core/rekey.py, the `rekey_data` command). Synthetic data, two keys."""

import ast
import hashlib
import io
import json
import secrets
import sys
from datetime import timedelta
from pathlib import Path
import pytest
from cryptography.exceptions import InvalidTag
from django.apps import apps
from django.conf import settings as django_settings
from django.core.files.storage import storages
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import models, transaction
from django.test import Client
from django.utils import timezone
from core import rekey
from core.crypto import b64encode, envelope_key_id
from core.runtime import crypto, decrypt_text, encrypt_text
from core.tenancy import tenant_context
from apps.audit.models import AuditEvent
from apps.audit.services import lock_audit_chain, verify_chain
from apps.documents.models import Document
from apps.documents.storage import read_object, reconcile_orphans
from apps.messaging.models import Message
from apps.relay.services import acknowledge, archived, delete_objects, envelope
from tests.rules import test_crypto as at_rest
from tests.support.acts import post, send
from tests.support.ceremony import JSON
from tests.support.content import Model, Office, report, run_worker, stored, wav

NEW = "rot2"


def add_key(settings, key_id=NEW):
    """Step one of a rotation: the new key joins the ring and becomes the current one; the old one stays."""
    settings.DATA_KEYS_JSON = json.dumps(
        {**json.loads(settings.DATA_KEYS_JSON), key_id: b64encode(secrets.token_bytes(32))}
    )
    settings.DATA_CURRENT_KEY = key_id
    crypto.cache_clear()


def remove_old_keys(settings):
    """The last step: only the current key is left in the ring."""
    current = settings.DATA_CURRENT_KEY
    settings.DATA_KEYS_JSON = json.dumps({current: json.loads(settings.DATA_KEYS_JSON)[current]})
    crypto.cache_clear()


def command(*args):
    """rekey_data as the operator runs it: (exit status, the JSON line it printed, that line as text)."""
    out, status = io.StringIO(), 0
    try:
        call_command("rekey_data", *args, stdout=out)
    except SystemExit as stop:
        status = stop.code
    return status, json.loads(out.getvalue()), out.getvalue()


def everywhere(cast, monkeypatch):
    """--all, with the worker's directory answering as it does for techmerion_worker."""
    import core.directory

    monkeypatch.setattr(
        core.directory, "all_business_ids", lambda: sorted(str(b.id) for b in (cast.A, cast.B, cast.C))
    )


def columns(business):
    """Every encrypted column of one business as it rests: {(table.column, row id): bytes}."""
    found = {}
    with tenant_context(business.id):
        for label, field, _purpose in rekey.FIELDS:
            model = apps.get_model(label)
            rows = model.objects.exclude(**{field: b""})
            if not hasattr(model, "unscoped"):
                rows = rows.filter(business_id=business.id)
            for pk, value in rows.values_list("pk", field):
                found[(f"{label}.{field}", str(pk))] = bytes(value)
    return found


def opened(business):
    """The same columns, opened as what each is: {(table.column, row id): text}."""
    purposes = {f"{label}.{field}": purpose for label, field, purpose in rekey.FIELDS}
    return {
        (where, pk): decrypt_text(value, purposes[where], business.id, pk)
        for (where, pk), value in columns(business).items()
    }


def files(business):
    """Every file of one business that still has its object: {id: (content, sha256, size, storage key)}."""
    with tenant_context(business.id):
        rows = list(Document.objects.filter(purged_at__isnull=True))
    return {str(row.id): (read_object(row), row.sha256, row.size, row.storage_key) for row in rows}


def contents(business):
    """Each file's content, sha256 and size: what must never change."""
    return {document_id: kept[:3] for document_id, kept in files(business).items()}


def key_ids(business):
    kept = {envelope_key_id(value) for value in columns(business).values()}
    for _content, _sha, _size, storage_key in files(business).values():
        with storages["default"].open(storage_key, "rb") as stream:
            kept.add(envelope_key_id(stream.read()))
    return kept


def a_working_office(cast, jobs, monkeypatch):
    """What an office and its clients leave on the server in ordinary use, through the pages and the worker: messages,
    a note, approvals, decisions, approved answers, deadlines and a payment, documents asked for and the client's
    answer, an update, an alert's note, a push subscription, an upload with its extracted text, an AI draft, a report
    with its notes and its withdrawal, a recording with its transcript, and a file at a second client."""
    assert post(
        cast,
        "owner_a",
        "channels/push/",
        {
            "kind": "webpush",
            "address": {
                "endpoint": "https://fcm.googleapis.com/fcm/send/synthetic-subscription",
                "keys": {"auth": "synthetic-auth", "p256dh": "synthetic-p256dh"},
            },
        },
    ).status_code in (200, 201)
    question = send(cast, "owner_a", at_rest.mark("question"))
    send(cast, "admin", at_rest.mark("reply"), reply_to=question)
    lines = post(
        cast,
        "admin",
        "office/requests/",
        {
            "lines": "SYNTHETIC bank statement\n\nSYNTHETIC invoices\n",
            "period": "2026-09",
            "note": at_rest.mark("asked"),
        },
    )
    assert lines.status_code == 201, lines.content
    line = lines.json()["lines"][1]
    with tenant_context(cast.A.id):
        shown = (
            apps.get_model("obligations.RequestLine").objects.get(id=line).revision
        )  # as the page carries it
    assert (
        post(
            cast, "rep", f"requests/{line}/missing/", {"note": at_rest.mark("missing"), "revision": shown}
        ).status_code
        == 200
    )
    assert (
        post(
            cast,
            "admin",
            "office/updates/",
            {
                "kind": "funding",
                "title": "SYNTHETIC programme",
                "body": at_rest.mark("update"),
                "kads": "69.20",
                "expires_at": (timezone.localdate() + timedelta(days=30)).isoformat(),
                "source_url": "",
            },
        ).status_code
        == 201
    )
    paid = Client(REMOTE_ADDR="127.0.0.1").post(
        cast.page(cast.A, "api/obligations/"),
        {
            # The key below is an obligation's own name, synthetic; not a secret.
            "key": "SYNTHETIC-vat-2030-10",  # gitleaks:allow
            "category": "vat",
            "amount": "1.234,56",
            "code": "RF18 5390 0754 7034",
            "due_date": "2030-11-30",
        },
        content_type="application/json",
        headers={"authorization": "Bearer " + cast.calendar_token},
    )
    assert paid.status_code == 201, paid.content
    assert (
        post(cast, "admin", f"office/messages/{question}/note/", {"body": at_rest.mark("note")}).status_code
        == 201
    )
    assert (
        post(
            cast,
            "admin",
            "approvals/create/",
            {
                "approver": cast.owner_a.pk,
                "kind": "internal",
                "title": "SYNTHETIC title",
                "description": at_rest.mark("description"),
            },
        ).status_code
        == 201
    )
    assert (
        post(
            cast,
            "admin",
            "office/decisions/",
            {"title": "SYNTHETIC title", "proposal": at_rest.mark("proposal")},
        ).status_code
        == 201
    )
    assert (
        post(
            cast,
            "admin",
            "office/knowledge/",
            {"title": "SYNTHETIC title", "body": at_rest.mark("knowledge")},
        ).status_code
        == 201
    )
    upload = cast.client("owner_a").post(
        cast.page(cast.A, "documents/upload/"),
        {"file": SimpleUploadedFile("statement.txt", at_rest.mark("upload").encode())},
        headers=JSON,
    )
    assert upload.status_code == 201, upload.content
    jobs.run()
    model = Model(
        text={"text": at_rest.mark("draft"), "sources": [], "topic": "unknown", "requires_accountant": True}
    )
    run_worker(cast.worker_token, cast.A, ["draft_reply"], model, monkeypatch)
    for write in at_rest.PLAINTEXT:
        write(cast)
    page = (
        f"<!doctype html><html><body><p>AFM {cast.A.afm} period 2026-09</p><script>x=1</script></body></html>"
    )
    office = Office(cast, jobs, monkeypatch, auto=True)
    submission = office.through(page.encode(), "report-2026-09.html", change_note=at_rest.mark("change"))
    assert (
        post(
            cast,
            "admin",
            f"office/publish/{submission.id}/approve/",
            {"version": 1, "rendered_review": True, "note": at_rest.mark("review")},
        ).status_code
        == 200
    )
    assert (
        post(
            cast,
            "admin",
            f"office/versions/{office.submission(submission.id).version_id}/withdraw/",
            {"note": at_rest.mark("withdrawn")},
        ).status_code
        == 200
    )
    assert (
        post(
            cast,
            "admin",
            "office/figures/",
            {"month": "2026-08", "income": "54321.10", "expenses": "12345.67", "as_of": "2026-08-31"},
        ).status_code
        == 201
    )
    report(cast.A, summary=at_rest.mark("summary"))
    voice = stored(
        cast.A,
        "voice-note.wav",
        wav(),
        source="client",
        uploaded_by=cast.owner_a,
        text=at_rest.mark("transcript"),
    )
    stored(cast.B, "beta.txt", raw=b"SYNTHETIC beta file", source="client", uploaded_by=cast.owner_b)
    with tenant_context(cast.A.id):
        asked = Message.objects.get(id=question)
    return asked, voice


# Nothing sealed is unknown to the rotation ------------------------------------------------------------------------


def _named_enc(node):
    name = getattr(node, "attr", None) or getattr(node, "id", None) or ""
    return name if name.endswith("_enc") else None


def _purposes_in_code():
    """Every (column, purpose) the code seals or opens with a purpose written out: `x.body_enc = encrypt_text(...,
    "message", ...)`, `body_enc=encrypt_text(...)` and `decrypt_text(x.body_enc, "message", ...)`."""
    root = Path(django_settings.BASE_DIR)
    found = set()

    def purpose(call):
        literal = call.args[1] if len(call.args) > 1 else None
        return literal.value if isinstance(literal, ast.Constant) and isinstance(literal.value, str) else None

    def calls(node, name):
        return [c for c in ast.walk(node) if isinstance(c, ast.Call) and getattr(c.func, "id", "") == name]

    for folder in ("apps", "core"):
        for path in (root / folder).rglob("*.py"):
            if "migrations" in path.parts or path.name == "rekey.py":
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Assign):
                    fields = [_named_enc(target) for target in node.targets]
                    found |= {
                        (field, purpose(call))
                        for field in fields
                        if field
                        for call in calls(node.value, "encrypt_text")
                    }
                elif isinstance(node, ast.keyword) and node.arg and node.arg.endswith("_enc"):
                    found |= {(node.arg, purpose(call)) for call in calls(node.value, "encrypt_text")}
                elif (
                    isinstance(node, ast.Call)
                    and getattr(node.func, "id", "") == "decrypt_text"
                    and node.args
                ):
                    field = _named_enc(node.args[0])
                    if field:
                        found.add((field, purpose(node)))
    return found


def test_every_encrypted_column_is_known_to_the_rotation():
    """A new *_enc column that core.rekey.FIELDS does not name would stay under the old key, unseen."""
    declared = {
        (model._meta.label, field.name)
        for model in apps.get_models()
        for field in model._meta.get_fields()
        if isinstance(field, models.BinaryField) and field.name.endswith("_enc")
    }
    assert declared == {(label, field) for label, field, _purpose in rekey.FIELDS}
    assert len(rekey.FIELDS) == len(declared)
    # And each is opened as the purpose the code seals it for: every (column, purpose) the code names, both ways.
    known = {(field, purpose) for _label, field, purpose in rekey.FIELDS}
    in_code = _purposes_in_code()
    assert in_code - known == set() and known - in_code == set()


def test_nothing_else_is_sealed_with_the_data_keys():
    """Besides the columns (core/runtime.py) and the files' objects (documents/storage.py), only the storage probe
    seals, and it deletes what it wrote. A new place that seals is added to core/rekey.py first, then here."""
    root = Path(django_settings.BASE_DIR)
    sealing = sorted(
        path.relative_to(root).as_posix()
        for folder in ("apps", "core", "tools")
        for path in (root / folder).rglob("*.py")
        if ".seal(" in path.read_text(encoding="utf-8") and "migrations" not in path.parts
    )
    assert sealing == [
        "apps/businesses/management/commands/check_providers.py",
        "apps/documents/storage.py",
        "core/rekey.py",
        "core/runtime.py",
    ]


# The rehearsal -----------------------------------------------------------------------------------------------------


def test_content_written_under_the_old_key_moves_to_the_new_one_and_the_old_key_can_go(
    cast, jobs, monkeypatch, settings
):
    asked, voice = a_working_office(cast, jobs, monkeypatch)
    with tenant_context(cast.A.id):
        lock_audit_chain()
        for kind, row in (("message", asked), ("file", voice)):
            acknowledge(kind, row.id, envelope(kind, row)[1])  # the office archive holds them
        envelopes = {kind: envelope(kind, row) for kind, row in (("message", asked), ("file", voice))}
    old = {
        business.id: (columns(business), opened(business), files(business)) for business in (cast.A, cast.B)
    }
    # 23 of the 27 encrypted columns are written here through the pages; the other four are held to their purpose by
    # test_every_encrypted_column_is_known_to_the_rotation.
    assert len({where for where, _pk in old[cast.A.id][0]}) >= 23
    assert key_ids(cast.A) == key_ids(cast.B) == {"v1"}
    total = sum(len(rested) + len(kept) for rested, _texts, kept in old.values())
    everywhere(cast, monkeypatch)

    add_key(settings)
    status, counted, _text = command("--all", "--dry-run")
    assert status == 2 and counted["old_keys_removable"] is False
    assert counted["verified"]["by_key"] == {"v1": total} and counted["verified"]["unreadable"] == {}
    for business in (cast.A, cast.B):  # a dry run writes nothing
        assert (columns(business), files(business)) == (old[business.id][0], old[business.id][2])

    status, done, text = command("--all", "--apply", "--expect-current", NEW)
    assert status == 0, done
    assert done["applied"]["rekeyed"] == total and done["applied"]["changed_meanwhile"] == 0
    assert done["verified"]["by_key"] == {NEW: total} and done["verified"]["clean"] is True
    assert done["old_keys_removable"] is True
    # Counts, table names and key ids: no content and no key.
    assert "SYNTHETIC" not in text and not any(
        value in text for value in json.loads(settings.DATA_KEYS_JSON).values()
    )

    remove_old_keys(settings)  # nothing below can lean on the old key
    for business in (cast.A, cast.B):
        rested, texts, kept = old[business.id]
        assert key_ids(business) == {NEW}
        assert opened(business) == texts  # every column says what it said, opened as what it is
        now = files(business)
        assert {i: f[:3] for i, f in now.items()} == {
            i: f[:3] for i, f in kept.items()
        }  # content, sha256, size
        assert all(now[i][3] != kept[i][3] for i in kept)  # each in a new object
        assert all(columns(business)[where] != value for where, value in rested.items())
        with tenant_context(business.id):
            assert verify_chain()["valid"]
            marks = list(AuditEvent.objects.filter(event="data.rekeyed").values_list("metadata", flat=True))
        # One line in the client's chain for what was moved in its own space; a push address is the person's, in a
        # table outside it.
        own = [where for where, _pk in rested if not where.startswith("accounts.")]
        assert len(marks) == 1 and marks[0]["to"] == NEW and marks[0]["items"] == len(own) + len(kept)
    # The office archive's acknowledgements still stand: an envelope is built from the content, not the ciphertext.
    with tenant_context(cast.A.id):
        fresh = {"message": Message.objects.get(id=asked.id), "file": Document.objects.get(id=voice.id)}
        for kind, row in fresh.items():
            assert envelope(kind, row) == envelopes[kind] and archived(kind, row)
    # The pages read it, and a file downloads.
    assert (
        at_rest.mark("question").encode()
        in cast.client("owner_a").get(cast.page(cast.A, "messages/")).content
    )
    assert cast.client("owner_a").get(cast.page(cast.A, f"documents/{voice.id}/download/")).status_code == 200
    # The old objects stayed for readers already on their way and leave with the sweep's orphan pass.
    store = Path(settings.STORAGES["default"]["OPTIONS"]["location"])
    old_objects = {kept[i][3] for _rested, _texts, kept in old.values() for i in kept}
    assert all((store / key).is_file() for key in old_objects)
    for business in (cast.A, cast.B):
        reconcile_orphans(business.id, older_than=timedelta(0))
        assert contents(business) == {i: f[:3] for i, f in old[business.id][2].items()}
    assert not any((store / key).exists() for key in old_objects)
    # Run again: nothing to do, nothing written, no second line in the audit chain.
    status, again, _text = command("--all", "--apply", "--expect-current", NEW)
    assert status == 0 and again["applied"]["rekeyed"] == 0 and again["old_keys_removable"] is True
    with tenant_context(cast.A.id):
        assert AuditEvent.objects.filter(event="data.rekeyed").count() == 1 and verify_chain()["valid"]


# Backups -----------------------------------------------------------------------------------------------------------


def bundle(cast, folder):
    """A backup's files and manifest as tools/backup.py writes them, and the objects as tools/restore_check.py puts
    them back after comparing each ciphertext with the manifest."""
    (folder / "objects").mkdir(parents=True)
    listed = []
    for business in (cast.A, cast.B):
        with tenant_context(business.id):
            rows = list(Document.objects.filter(purged_at__isnull=True).values_list("id", "storage_key"))
        for document_id, storage_key in rows:
            with storages["default"].open(storage_key, "rb") as stream:
                raw = stream.read()
            (folder / "objects" / f"{document_id}.cipher").write_bytes(raw)
            listed.append(
                {
                    "id": str(document_id),
                    "business_id": str(business.id),
                    "storage_key": storage_key,
                    "file": f"{document_id}.cipher",
                    "ciphertext_sha256": hashlib.sha256(raw).hexdigest(),
                }
            )
    (folder / "manifest.json").write_text(
        json.dumps({"documents": listed, "table_counts": {}, "contains_keys": False})
    )
    restored = folder / "restored"
    for item in listed:
        raw = (folder / "objects" / item["file"]).read_bytes()
        assert hashlib.sha256(raw).hexdigest() == item["ciphertext_sha256"]
        (restored / item["storage_key"]).parent.mkdir(parents=True, exist_ok=True)
        (restored / item["storage_key"]).write_bytes(raw)
    return restored, len(listed)


def restore_verify(folder, restored, monkeypatch, capsys):
    """The restore drill's last step (tools/restore_verify.py): every restored file opens with the app's keys."""
    from tools import restore_verify as drill

    capsys.readouterr()
    with monkeypatch.context() as patch:
        patch.setattr(sys, "argv", ["restore_verify", "--bundle", str(folder), "--objects", str(restored)])
        drill.main()
    return json.loads(capsys.readouterr().out)["documents_decrypted"]


def test_a_backup_made_after_the_rotation_restores_with_the_new_key_alone(
    cast, jobs, monkeypatch, settings, tmp_path, capsys
):
    a_working_office(cast, jobs, monkeypatch)
    everywhere(cast, monkeypatch)
    before, count = bundle(cast, tmp_path / "before")
    add_key(settings)
    assert command("--all", "--apply", "--expect-current", NEW)[0] == 0
    after, same_count = bundle(cast, tmp_path / "after")
    assert same_count == count and count >= 4
    assert (
        restore_verify(tmp_path / "before", before, monkeypatch, capsys) == count
    )  # while the ring holds both keys
    remove_old_keys(settings)
    assert restore_verify(tmp_path / "after", after, monkeypatch, capsys) == count
    # A backup from before the rotation is still under the old key: that key is kept, outside the server, for as long
    # as such a backup is.
    with pytest.raises(ValueError, match="Unsupported encrypted object"):
        restore_verify(tmp_path / "before", before, monkeypatch, capsys)


# Stopping, racing, refusing ---------------------------------------------------------------------------------------


def test_a_run_that_stops_halfway_loses_nothing_and_the_next_one_finishes(cast, settings, monkeypatch):
    for number in range(3):
        stored(
            cast.A,
            f"file-{number}.txt",
            raw=f"SYNTHETIC file {number}".encode(),
            text=f"SYNTHETIC text {number}",
        )
    send(cast, "owner_a", "SYNTHETIC question")
    texts, kept = opened(cast.A), contents(cast.A)
    add_key(settings)
    storage = storages["default"]
    real_save = type(storage).save

    # The store fails while the second file's new object is written.
    with monkeypatch.context() as patch:
        saved = []

        def full_after_one(name, content, *args, **kwargs):
            if saved:
                raise OSError("synthetic: no space left")
            saved.append(name)
            return real_save(storage, name, content, *args, **kwargs)

        patch.setattr(storage, "save", full_after_one)
        status, stopped, _text = command("--business", str(cast.A.id), "--apply", "--expect-current", NEW)
    assert (
        status == 2
        and stopped["applied"]["failures"] == ["OSError"]
        and stopped["old_keys_removable"] is False
    )
    assert stopped["verified"]["by_key"]["v1"] == 2  # the two files it did not reach: counted, not guessed
    assert opened(cast.A) == texts and contents(cast.A) == kept

    # The process is killed between writing a file's new object and moving its row to it.
    from apps.audit import services as audit

    real_lock, written = audit.lock_audit_chain, []
    with monkeypatch.context() as patch:

        def save_and_note(name, content, *args, **kwargs):
            written.append(real_save(storage, name, content, *args, **kwargs))
            return written[-1]

        def killed_before_the_move():
            if written:
                raise KeyboardInterrupt("synthetic: the container was stopped")
            return real_lock()

        patch.setattr(storage, "save", save_and_note)
        patch.setattr(audit, "lock_audit_chain", killed_before_the_move)
        with pytest.raises(KeyboardInterrupt):
            command("--business", str(cast.A.id), "--apply", "--expect-current", NEW)
    assert len(written) == 1 and opened(cast.A) == texts and contents(cast.A) == kept
    with tenant_context(cast.A.id):
        assert not Document.objects.filter(storage_key__in=written).exists()  # the stray copy is nobody's

    status, finished, _text = command("--business", str(cast.A.id), "--apply", "--expect-current", NEW)
    assert status == 0 and finished["verified"]["clean"] is True and finished["applied"]["rekeyed"] == 2
    assert finished["old_keys_removable"] is False  # the businesses named were covered, not every business
    remove_old_keys(settings)
    assert opened(cast.A) == texts and contents(cast.A) == kept
    reconcile_orphans(cast.A.id, older_than=timedelta(0))  # the stray copy and the old objects leave together
    store = Path(settings.STORAGES["default"]["OPTIONS"]["location"])
    assert not (store / written[0]).exists() and contents(cast.A) == kept
    with tenant_context(cast.A.id):
        assert verify_chain()["valid"]


def test_what_someone_wrote_meanwhile_is_never_overwritten(cast, settings, monkeypatch):
    question = send(cast, "owner_a", "SYNTHETIC question")
    add_key(settings)
    real = crypto()

    class WritesMeanwhile:
        """The envelope, with another writer saving the row between this pass's read and its write."""

        current, keys = real.current, real.keys

        def open(self, *args):
            return real.open(*args)

        def seal(self, data, purpose, business, object_id):
            if purpose == "message" and data == b"SYNTHETIC question":
                with transaction.atomic():
                    Message.objects.filter(id=object_id).update(
                        body_enc=real.seal(b"SYNTHETIC edited meanwhile", purpose, business, object_id)
                    )
            return real.seal(data, purpose, business, object_id)

    monkeypatch.setattr(rekey, "crypto", lambda: WritesMeanwhile())
    done = rekey.run([str(cast.A.id)], apply=True)
    assert done.changed == 1 and not done.failed
    with tenant_context(cast.A.id):
        row = Message.objects.get(id=question)
    assert decrypt_text(row.body_enc, "message", row.business_id, row.id) == "SYNTHETIC edited meanwhile"


def test_a_rekeyed_item_still_opens_only_as_itself(cast, settings):
    first = send(cast, "owner_a", "SYNTHETIC first")
    second = send(cast, "owner_a", "SYNTHETIC second")
    one, two = (
        stored(cast.A, "one.txt", raw=b"SYNTHETIC one"),
        stored(cast.A, "two.txt", raw=b"SYNTHETIC two"),
    )
    add_key(settings)
    assert command("--business", str(cast.A.id), "--apply", "--expect-current", NEW)[0] == 0
    remove_old_keys(settings)
    with tenant_context(cast.A.id):
        body = bytes(Message.objects.get(id=first).body_enc)
        assert body.startswith(b"TMD2:" + NEW.encode() + b":")
        Message.objects.filter(id=second).update(body_enc=body)
        moved = Message.objects.get(id=second)
        one, two = Document.objects.get(id=one.id), Document.objects.get(id=two.id)
    assert decrypt_text(body, "message", cast.A.id, first) == "SYNTHETIC first"
    with pytest.raises(InvalidTag):
        decrypt_text(moved.body_enc, "message", moved.business_id, moved.id)
    with pytest.raises(InvalidTag):
        decrypt_text(body, "internal-note", cast.A.id, first)
    with pytest.raises(InvalidTag):
        decrypt_text(body, "message", cast.B.id, first)
    assert read_object(one) == b"SYNTHETIC one"
    two.storage_key = one.storage_key
    with pytest.raises(InvalidTag):
        read_object(two)


def test_an_item_that_does_not_open_is_left_alone_and_keeps_the_old_key(cast, settings, monkeypatch):
    good = send(cast, "owner_a", "SYNTHETIC good")
    bad = send(cast, "owner_a", "SYNTHETIC bad")
    with tenant_context(cast.A.id):
        foreign = encrypt_text("SYNTHETIC sealed for something else", "message", cast.A.id, good)
        Message.objects.filter(id=bad).update(body_enc=foreign)
    everywhere(cast, monkeypatch)
    add_key(settings)
    status, done, _text = command("--all", "--apply", "--expect-current", NEW)
    assert status == 2 and done["old_keys_removable"] is False
    assert done["verified"]["unreadable"] == {"messaging.Message.body_enc": 1}
    assert done["verified"]["items"]["messaging.Message.body_enc"]["v1"] == 1
    with tenant_context(cast.A.id):
        assert bytes(Message.objects.get(id=bad).body_enc) == foreign  # untouched
        assert bytes(Message.objects.get(id=good).body_enc).startswith(b"TMD2:" + NEW.encode() + b":")


def test_a_purged_file_whose_object_has_not_left_yet_holds_the_old_key_back(cast, settings, monkeypatch):
    leaving = stored(cast.A, "leaving.txt", raw=b"SYNTHETIC leaving")
    stored(cast.A, "staying.txt", raw=b"SYNTHETIC staying")
    with tenant_context(cast.A.id):
        Document.objects.filter(id=leaving.id).update(purged_at=timezone.now() - timedelta(minutes=5))
    everywhere(cast, monkeypatch)
    add_key(settings)
    status, done, _text = command("--all", "--apply", "--expect-current", NEW)
    assert status == 2 and done["verified"]["purged_files_still_leaving"] == 1
    assert done["verified"]["by_key"] == {NEW: 1} and done["old_keys_removable"] is False
    with tenant_context(cast.A.id):
        assert (
            Document.objects.get(id=leaving.id).storage_key == leaving.storage_key
        )  # not moved: it is going
    delete_objects(cast.A.id, now=timezone.now() + timedelta(hours=2))  # the sweep, an hour after the purge
    status, done, _text = command("--all", "--dry-run")
    assert status == 0 and done["old_keys_removable"] is True


def test_apply_needs_the_new_key_named_and_current(cast, settings):
    send(cast, "owner_a", "SYNTHETIC question")
    rested = columns(cast.A)
    add_key(settings)
    for extra in (
        [],
        ["--expect-current", "v1"],
    ):  # not named; or a container still started with the old setting
        with pytest.raises(CommandError, match="expect-current"):
            call_command("rekey_data", "--business", str(cast.A.id), "--apply", *extra, stdout=io.StringIO())
    assert columns(cast.A) == rested


def test_the_web_role_cannot_list_every_business_for_a_rotation(cast):
    """TENANT-04 for the list a rotation uses: the closed businesses too, and the worker role only."""
    from core.directory import all_business_ids

    with pytest.raises(Exception, match="permission denied"):
        with transaction.atomic():
            all_business_ids()
