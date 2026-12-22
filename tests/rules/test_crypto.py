"""CRYPTO-01..04: client content rests only encrypted, each ciphertext opens only as what it was sealed for, keyrings
fail closed and keep old keys, and object storage counts only an explicit refusal as private."""

import json
import os
import secrets
import subprocess
import sys
from datetime import timedelta
import pytest
from cryptography.exceptions import InvalidTag
from django.conf import settings as django_settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import ProgrammingError, connection, transaction
from django.utils import timezone
from core.crypto import Envelope, b64encode
from core.runtime import crypto, decrypt_text, encrypt_text
from core.tenancy import tenant_context
from apps.documents.storage import read_object
from apps.audit.services import lock_audit_chain
from apps.businesses.services import raise_alert
from apps.messaging.models import Message
from tests.support.acts import post, send
from tests.support.ceremony import JSON
from tests.support.content import Model, Office, run_worker, stored


def mark(kind):
    return f"SYNTHETIC-AT-REST-{kind}"


def plaintext(business, marker):
    """Every column, in every table the runtime role can read, that holds `marker` as plain text or plain bytes,
    read inside `business` (row-level security shows its rows). What a copy of the database would show without the
    content keys."""
    hits = []
    with tenant_context(business.id), connection.cursor() as cursor:
        cursor.execute(
            "SELECT table_name, column_name, data_type FROM information_schema.columns WHERE "
            "table_schema = 'public' AND data_type IN ('text', 'character varying', 'bytea', 'jsonb', 'json')"
        )
        for table, column, kind in cursor.fetchall():
            test = (
                f"position(convert_to(%s, 'UTF8') in \"{column}\") > 0"
                if kind == "bytea"
                else f'"{column}"::text LIKE %s'
            )
            try:
                with transaction.atomic():
                    cursor.execute(
                        f'SELECT count(*) FROM "{table}" WHERE {test}',
                        [marker if kind == "bytea" else f"%{marker}%"],
                    )
                    if cursor.fetchone()[0]:
                        hits.append(f"{table}.{column}")
            except ProgrammingError:  # a table the runtime role may not read (none is expected)
                hits.append(f"{table}: unreadable")
    return hits


def stored_objects(tmp_path):
    return [path.read_bytes() for path in (tmp_path / "ciphertext").rglob("*") if path.is_file()]


def due():
    return (timezone.now() + timedelta(days=7)).isoformat()


# CRYPTO-01: content at rest ---------------------------------------------------------------------------------------


def test_client_content_rests_only_encrypted(cast, jobs, monkeypatch, tmp_path):
    question = send(cast, "owner_a", mark("question"))
    send(cast, "admin", mark("reply"), reply_to=question)
    assert post(cast, "admin", f"office/messages/{question}/note/", {"body": mark("note")}).status_code == 201
    assert (
        post(
            cast,
            "admin",
            "approvals/create/",
            {
                "approver": cast.owner_a.pk,
                "kind": "internal",
                "title": "SYNTHETIC title",
                "description": mark("description"),
            },
        ).status_code
        == 201
    )
    assert (
        post(
            cast, "admin", "office/decisions/", {"title": "SYNTHETIC title", "proposal": mark("proposal")}
        ).status_code
        == 201
    )
    assert (
        post(
            cast, "admin", "office/knowledge/", {"title": "SYNTHETIC title", "body": mark("knowledge")}
        ).status_code
        == 201
    )
    upload = cast.client("owner_a").post(
        cast.page(cast.A, "documents/upload/"),
        {"file": SimpleUploadedFile("statement.txt", mark("upload").encode())},
        headers=JSON,
    )
    assert upload.status_code == 201, upload.content
    jobs.run()
    model = Model(
        text={"text": mark("draft"), "sources": [], "topic": "unknown", "requires_accountant": True}
    )
    run_worker(cast.worker_token, cast.A, ["draft_reply"], model, monkeypatch)
    assert not model.failures and model.calls, "the draft was written"
    for kind in ("question", "reply", "note", "description", "proposal", "knowledge", "upload", "draft"):
        assert plaintext(cast.A, mark(kind)) == [], kind
    assert not any(mark("upload").encode() in raw for raw in stored_objects(tmp_path))


def approval_comment(cast):
    asked = post(
        cast,
        "admin",
        "approvals/create/",
        {"approver": cast.owner_a.pk, "kind": "internal", "title": "SYNTHETIC title"},
    ).json()["id"]
    assert (
        post(
            cast,
            "owner_a",
            f"approvals/{asked}/decide/",
            {"decision": "approved", "version": 1, "comment": mark("comment")},
        ).status_code
        == 200
    )
    return mark("comment")


def obligation_instructions(cast):
    assert (
        post(
            cast,
            "admin",
            "office/obligations/create/",
            {"title": "SYNTHETIC title", "due_at": due(), "action_text": mark("instructions")},
        ).status_code
        == 201
    )
    return mark("instructions")


def verification_note(cast):
    item = post(
        cast,
        "admin",
        "office/obligations/create/",
        {"title": "SYNTHETIC title", "due_at": due(), "action_text": "SYNTHETIC"},
    ).json()["id"]
    assert (
        post(
            cast,
            "clerk",
            f"obligations/{item}/action/",
            {"action": "complete", "note": mark("verification"), "revision": 1},
        ).status_code
        == 200
    )
    return mark("verification")


def alert_note(cast):
    with tenant_context(cast.A.id):
        lock_audit_chain()
        alert = raise_alert("device_request", "membership", cast.members[("rep", "A")].id, "SYNTHETIC")
    assert (
        post(
            cast, "admin", f"office/alerts/{alert.id}/act/", {"action": "resolve", "note": mark("alert")}
        ).status_code
        == 200
    )
    return mark("alert")


PLAINTEXT = [approval_comment, obligation_instructions, verification_note, alert_note]


@pytest.mark.parametrize("write", PLAINTEXT, ids=[f.__name__ for f in PLAINTEXT])
def test_free_text_about_a_client_rests_only_encrypted(cast, write):
    assert plaintext(cast.A, write(cast)) == []


def test_a_reports_change_note_and_its_review_note_rest_only_encrypted(cast, jobs, monkeypatch):
    page = (
        f"<!doctype html><html><body><p>AFM {cast.A.afm} period 2026-09</p><script>x=1</script></body></html>"
    )
    office = Office(cast, jobs, monkeypatch, auto=True)
    submission = office.through(page.encode(), "report-2026-09.html", change_note=mark("change"))
    assert submission.status == "ready", submission.script_checks  # the script waits for a person
    approved = post(
        cast,
        "admin",
        f"office/publish/{submission.id}/approve/",
        {"version": 1, "rendered_review": True, "note": mark("review")},
    )
    assert approved.status_code == 200, approved.content
    for kind in ("change", "review"):
        assert plaintext(cast.A, mark(kind)) == [], kind
    version = office.submission(submission.id).version
    shown = cast.client("owner_a").get(cast.page(cast.A, f"numbers/{version.id}/"))
    assert mark("change") in shown.content.decode()  # the client still reads what changed


def test_monthly_figures_and_published_datasets_rest_only_encrypted(cast, jobs, monkeypatch):
    """Pre-RELAY_PURGE closure: neither MonthFigures amounts nor Dataset figures appear as plaintext in PostgreSQL."""
    from decimal import Decimal
    from apps.numbers.models import Dataset, MonthFigures

    saved = post(
        cast,
        "admin",
        "office/figures/",
        {
            "month": "2026-08",
            "income": "987654.32",
            "expenses": "123456.78",
            "vat": "45678.90",
            "as_of": "2026-08-31",
            "final": "on",
        },
    )
    assert saved.status_code == 201, saved.content
    for figure in ("987654.32", "123456.78", "45678.90"):
        assert plaintext(cast.A, figure) == [], figure
    with tenant_context(cast.A.id):
        row = MonthFigures.objects.get(month="2026-08")
        assert (row.income, row.expenses, row.vat) == (
            Decimal("987654.32"),
            Decimal("123456.78"),
            Decimal("45678.90"),
        )
        assert bytes(row.figures_enc).startswith(b"TMD2:")

    csv_body = f"afm,period,sales\n{cast.A.afm},2026-09,765432.10\n"
    office = Office(cast, jobs, monkeypatch, auto=True)
    submission = office.through(
        csv_body.encode("utf-8"),
        f"figures-{cast.A.afm}-2026-09.csv",
        Model(
            afm={
                "afm": cast.A.afm,
                "period": "2026-09",
                "evidence": f"{cast.A.afm},2026-09",
                "conflicts": [],
            },
            consistent={"consistent": True, "reason": "synthetic"},
        ),
        mapping={
            "afm": "afm",
            "period": "period",
            "figures": {mark("dataset"): {"column": "sales", "explanation": "SYNTHETIC", "unit": "EUR"}},
        },
    )
    assert submission.status == "published", submission.script_checks
    assert plaintext(cast.A, mark("dataset")) == []
    assert plaintext(cast.A, "765432.10") == []
    with tenant_context(cast.A.id):
        ds = Dataset.objects.get(version=submission.version)
        assert ds.figures[mark("dataset")]["value"] == "765432.10"
        assert bytes(ds.figures_enc).startswith(b"TMD2:")


# CRYPTO-02: randomized, authenticated, bound to business, purpose and object -------------------------------------


def test_the_same_text_seals_differently_each_time(cast):
    first = encrypt_text("SYNTHETIC", "message", cast.A.id, "object-1")
    second = encrypt_text("SYNTHETIC", "message", cast.A.id, "object-1")
    assert first != second
    assert (
        decrypt_text(first, "message", cast.A.id, "object-1")
        == decrypt_text(second, "message", cast.A.id, "object-1")
        == "SYNTHETIC"
    )


@pytest.mark.parametrize(
    "opened_as", ["another business", "another purpose", "another object", "a changed byte"]
)
def test_a_ciphertext_opens_only_as_what_it_was_sealed_for(cast, opened_as):
    sealed = encrypt_text("SYNTHETIC", "message", cast.A.id, "object-1")
    business, purpose, object_id = cast.A.id, "message", "object-1"
    if opened_as == "another business":
        business = cast.B.id
    elif opened_as == "another purpose":
        purpose = "draft"
    elif opened_as == "another object":
        object_id = "object-2"
    else:
        sealed = sealed[:-1] + bytes([sealed[-1] ^ 1])
    with pytest.raises(InvalidTag):
        decrypt_text(sealed, purpose, business, object_id)


def test_a_message_body_copied_onto_another_message_does_not_open(cast):
    first = send(cast, "owner_a", "SYNTHETIC first")
    second = send(cast, "owner_a", "SYNTHETIC second")
    with tenant_context(cast.A.id):
        body = Message.objects.get(id=first).body_enc
        Message.objects.filter(id=second).update(body_enc=body)
        moved = Message.objects.get(id=second)
    with pytest.raises(InvalidTag):
        decrypt_text(moved.body_enc, "message", moved.business_id, moved.id)


def test_a_stored_file_swapped_under_another_document_does_not_open(cast):
    first = stored(cast.A, "first.txt", raw=b"SYNTHETIC first")
    second = stored(cast.A, "second.txt", raw=b"SYNTHETIC second")
    second.storage_key = first.storage_key
    with pytest.raises(InvalidTag):
        read_object(second)


# CRYPTO-03: keyrings fail closed; rotation keeps what retained ciphertext needs ---------------------------------


def key():
    return b64encode(secrets.token_bytes(32))


@pytest.mark.parametrize(
    "keys,current,error",
    [
        ({}, "v1", "Current encryption key is missing"),
        ({"v1": b64encode(b"short")}, "v1", "Data keys must be 256 bits"),
        ({"v-1": key()}, "v-1", "Invalid key identifier"),
        ({"v" * 25: key()}, "v" * 25, "Invalid key identifier"),
    ],
    ids=["no current key", "short key", "key id not alphanumeric", "key id too long"],
)
def test_a_malformed_keyring_is_refused(keys, current, error):
    with pytest.raises(ValueError, match=error):
        Envelope(keys, current)


def test_the_app_does_not_start_with_a_malformed_keyring(tmp_path):
    env = {
        **os.environ,
        "DATA_KEYS_JSON": json.dumps({"v1": b64encode(b"short")}),
        "DATA_CURRENT_KEY": "v1",
        "TECHMERION_MODE": "test",
        "DJANGO_SETTINGS_MODULE": "config.settings",
        "DJANGO_SECRET_KEY": "synthetic-" + secrets.token_hex(24),
    }
    run = subprocess.run(
        [sys.executable, "-c", "import django; django.setup()"],
        cwd=django_settings.BASE_DIR,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert run.returncode != 0 and "Data keys must be 256 bits" in run.stderr


def test_rotation_keeps_old_ciphertext_readable_and_seals_new_with_the_new_key(cast, settings):
    old = stored(cast.A, "old.txt", raw=b"SYNTHETIC old")
    keys = json.loads(settings.DATA_KEYS_JSON)
    settings.DATA_KEYS_JSON = json.dumps({**keys, "rot2": key()})
    settings.DATA_CURRENT_KEY = "rot2"
    crypto.cache_clear()
    assert read_object(old) == b"SYNTHETIC old"
    new = stored(cast.A, "new.txt", raw=b"SYNTHETIC new")
    with open(
        os.path.join(settings.STORAGES["default"]["OPTIONS"]["location"], new.storage_key), "rb"
    ) as handle:
        assert handle.read().startswith(b"TMD2:rot2:")
    settings.DATA_KEYS_JSON = json.dumps({"rot2": json.loads(settings.DATA_KEYS_JSON)["rot2"]})
    crypto.cache_clear()
    with pytest.raises(ValueError, match="Unsupported encrypted object"):
        read_object(old)  # why a rotation keeps every key that retained ciphertext still needs


# CRYPTO-04: only an explicit refusal proves object storage private ----------------------------------------------


class Bucket:
    """Stands in for an unsigned boto3 S3 client: each probe answers with an HTTP status, or no answer at all."""

    def __init__(self, answers):
        self.answers = answers

    def _answer(self, name):
        from botocore.exceptions import ClientError, EndpointConnectionError

        status = self.answers.get(name, 403)
        if status is None:
            raise EndpointConnectionError(endpoint_url="https://storage.invalid")
        if status >= 400:
            raise ClientError(
                {"Error": {"Code": str(status)}, "ResponseMetadata": {"HTTPStatusCode": status}}, name
            )
        return {}

    def head_object(self, **kwargs):
        return self._answer("head")

    def get_object(self, **kwargs):
        return self._answer("get")

    def list_objects_v2(self, **kwargs):
        return self._answer("list")


@pytest.fixture
def bucket(settings, monkeypatch):
    import boto3

    settings.S3_ENDPOINT, settings.S3_REGION, settings.S3_BUCKET = (
        "https://storage.invalid",
        "eu-central",
        "synthetic",
    )
    settings.S3_ADDRESSING_STYLE, settings.S3_PUBLIC_ALIASES = "path", []
    answers = {}
    monkeypatch.setattr(boto3, "client", lambda *args, **kwargs: Bucket(answers))
    return answers


@pytest.mark.parametrize(
    "answers,verdict",
    [
        ({}, ""),
        ({"head": 401, "get": 401, "list": 401}, ""),
        ({"get": 200}, "PUBLIC: anonymous get object succeeded"),
        ({"list": 200}, "PUBLIC: anonymous list bucket succeeded"),
        ({"head": 404}, "privacy inconclusive: anonymous head object answered HTTP 404, expected 401/403"),
        (
            {"head": None},
            "privacy inconclusive: anonymous head object got no answer (EndpointConnectionError)",
        ),
    ],
)
def test_object_storage_counts_as_private_only_on_explicit_refusal(bucket, answers, verdict):
    from apps.businesses.management.commands.check_providers import s3_anonymous_refusals

    bucket.update(answers)
    assert s3_anonymous_refusals("probe/synthetic") == verdict


@pytest.mark.parametrize(
    "alias,verdict",
    [
        (403, ""),
        (200, "privacy inconclusive: public alias answered HTTP 200, expected 401/403"),
        (None, "privacy inconclusive: a public alias did not answer"),
    ],
)
def test_a_public_alias_counts_as_private_only_on_explicit_refusal(
    bucket, settings, monkeypatch, alias, verdict
):
    import httpx
    from apps.businesses.management.commands.check_providers import s3_anonymous_refusals

    settings.S3_PUBLIC_ALIASES = ["https://public.invalid/synthetic"]

    def get(url, **kwargs):
        if alias is None:
            raise httpx.ConnectError("synthetic: no answer")
        return httpx.Response(alias)

    monkeypatch.setattr(httpx, "get", get)
    assert s3_anonymous_refusals("probe/synthetic") == verdict
