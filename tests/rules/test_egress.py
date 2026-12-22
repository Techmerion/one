"""EGRESS-01..05: nothing leaves the server once the person, device, right or file it was meant for is gone: file bytes
at the release gate, queued notices at delivery, AI input at the worker's claim, a voice copy only of the words
released, and AI processing only through approved zero-retention providers."""

import json
from datetime import timedelta
import pytest
from django.test import Client
from django.utils import timezone
from core.runtime import encrypt_text
from core.tenancy import tenant_context
from apps.accounts.models import Device, Person
from apps.ai_jobs.models import AIJob, KnowledgeItem
from apps.businesses.models import BusinessSettings, FirmStaff, Membership
from apps.documents.models import Document
from apps.messaging.models import Message
from tests.support import world
from tests.support.acts import flags, page, post, send, set_rights
from tests.support.ceremony import JSON
from tests.support.content import Model, report, run_worker, stored
from tests.support.defects import given
from tests.support.outbox import deliver, notices

SECRET = b"SYNTHETIC-RELEASED-BYTES"


# EGRESS-01: the release gate reads everything again after the file's bytes are read ----------------------------


@pytest.fixture
def during_read(monkeypatch):
    """Changes to run while a file's bytes are read, outside any transaction, where a revocation committed by
    another request lands."""
    from apps.documents import services, storage

    changes = []
    original = storage.read_object

    def read(document, *args, **kwargs):
        raw = original(document, *args, **kwargs)
        for change in changes:
            change()
        return raw

    monkeypatch.setattr(storage, "read_object", read)
    monkeypatch.setattr(services, "read_object", read)
    return changes


def revocation(cast, what, doc):
    def change():
        if what == "device revoked":
            Device.objects.filter(id=cast.devices["rep"].id).update(revoked_at=timezone.now())
            return
        if what == "person deactivated":
            Person.objects.filter(pk=cast.rep.pk).update(is_active=False)
            return
        with tenant_context(cast.A.id):
            if what == "file withdrawn":
                Document.objects.filter(id=doc.id).update(withdrawn=True)
            elif what == "file replaced":
                Document.objects.filter(id=doc.id).update(sha256="0" * 64)
            elif what == "right removed":
                Membership.objects.filter(id=cast.members[("rep", "A")].id).update(rights=["messages"])
            elif what == "membership ended":
                Membership.objects.filter(id=cast.members[("rep", "A")].id).update(active=False)
            elif what == "device's access revoked":
                Device.objects.filter(id=cast.devices["rep"].id).update(revoked_at=timezone.now())
            elif what == "downloads paused":
                BusinessSettings.objects.update(downloads_paused=True)

    return change


RELEASES = {
    "view": lambda cast, doc: cast.client("rep").get(
        cast.page(cast.A, f"documents/{doc.id}/view/"), headers=JSON
    ),
    "download": lambda cast, doc: cast.client("rep").get(
        cast.page(cast.A, f"documents/{doc.id}/download/"), headers=JSON
    ),
    "bank pack": lambda cast, doc: post(cast, "rep", "documents/bank-pack/", {"ids": [str(doc.id)]}),
}
REVOCATIONS = [
    "file withdrawn",
    "file replaced",
    "right removed",
    "membership ended",
    "device's access revoked",
    "device revoked",
    "person deactivated",
    "downloads paused",
]
GATES = [
    (release, what)
    for release in RELEASES
    for what in REVOCATIONS
    if not (release == "view" and what == "downloads paused")
]


@pytest.mark.parametrize("release", list(RELEASES))
def test_an_unchanged_file_passes_the_release_gate(cast, during_read, release):
    doc = stored(cast.A, "statement.txt", raw=SECRET, published=True)
    response = RELEASES[release](cast, doc)
    assert response.status_code == 200, response.content[:200]
    assert SECRET in response.content or response.content.startswith(b"PK")


@pytest.mark.parametrize("release,what", GATES, ids=[f"{r}, {w}" for r, w in GATES])
def test_a_revocation_while_the_bytes_are_read_wins(cast, during_read, release, what):
    doc = stored(cast.A, "statement.txt", raw=SECRET, published=True)
    during_read.append(revocation(cast, what, doc))
    response = RELEASES[release](cast, doc)
    assert response.status_code in (401, 403, 404, 409, 423), (response.status_code, response.content[:200])
    assert SECRET not in response.content and not response.content.startswith(b"PK")


# EGRESS-02: a queued notice is checked again when the courier takes it ------------------------------------------


def staff_deactivated(cast):
    send(cast, "owner_a", "SYNTHETIC question")
    FirmStaff.objects.filter(person=cast.clerk).update(active=False)
    return "clerk", "message:"


def membership_ended(cast):
    send(cast, "admin", "SYNTHETIC answer", reply_to=send(cast, "helper", "SYNTHETIC question"))
    with tenant_context(cast.A.id):
        Membership.objects.filter(id=cast.members[("helper", "A")].id).update(active=False)
    return "helper", "reply:"


def person_deactivated(cast):
    send(cast, "admin", "SYNTHETIC answer", reply_to=send(cast, "owner_a", "SYNTHETIC question"))
    Person.objects.filter(pk=cast.owner_a.pk).update(is_active=False)
    return "owner_a", "reply:"


def approval_decided(cast):
    created = post(
        cast,
        "admin",
        "approvals/create/",
        {"approver": cast.owner_a.pk, "kind": "internal", "title": "SYNTHETIC approval"},
    )
    assert (
        post(
            cast,
            "owner_a",
            f"approvals/{created.json()['id']}/decide/",
            {"decision": "approved", "version": 1},
        ).status_code
        == 200
    )
    return "owner_a", "approval:"


def tasks_right_removed(cast):
    due = (timezone.now() + timedelta(days=7)).isoformat()
    assert (
        post(
            cast,
            "admin",
            "office/obligations/create/",
            {"title": "SYNTHETIC filing", "due_at": due, "action_text": "SYNTHETIC instructions"},
        ).status_code
        == 201
    )
    set_rights(cast, "rep", set(world.NO_PAYROLL) - {"tasks"})
    return "rep", "obligation-created:"


LOSSES = [staff_deactivated, membership_ended, person_deactivated, approval_decided, tasks_right_removed]


# A notice still goes out after its recipient lost the right to its subject (a reply, an approval's file): it names
# nothing, and the page it opens applies the reader's rights then.
@pytest.mark.parametrize("loss", LOSSES, ids=[f.__name__ for f in LOSSES])
def test_a_notice_waiting_for_someone_who_lost_it_is_cancelled_not_sent(cast, loss):
    who, prefix = loss(cast)
    given(notices(cast, who, prefix) == {"queued"}, "the notice waits for the courier")
    courier = deliver(cast)
    assert notices(cast, who, prefix) == {"cancelled"}
    assert cast.people[who].email not in [destination for _c, destination, _p in courier.sent]


# EGRESS-03: the worker gets a question only while its asker may still read it -----------------------------------


def claim(cast, *kinds):
    response = Client(REMOTE_ADDR="127.0.0.1").post(
        cast.page(cast.A, "internal/jobs/claim/"),
        {"kinds": list(kinds)},
        content_type="application/json",
        headers=world.worker_headers(cast.worker_token),
    )
    assert response.status_code == 200, response.content
    return response


def asked(cast, change):
    set_rights(cast, "rep", world.ALL)
    send(cast, "rep", "SYNTHETIC-PAYROLL-QUESTION", required_right="payroll")
    if change == "lost payroll":
        set_rights(cast, "rep", world.NO_PAYROLL)
    elif change == "lost messages":
        set_rights(cast, "rep", set(world.ALL) - {"messages"})
    elif change == "membership ended":
        with tenant_context(cast.A.id):
            Membership.objects.filter(id=cast.members[("rep", "A")].id).update(active=False)
    elif change == "person deactivated":
        Person.objects.filter(pk=cast.rep.pk).update(is_active=False)


def test_a_question_reaches_the_worker_while_its_asker_may_read_it(cast):
    asked(cast, None)
    job = claim(cast, "draft_reply").json()["job"]
    assert job and job["input"]["question"] == "SYNTHETIC-PAYROLL-QUESTION"


@pytest.mark.parametrize(
    "change", ["lost payroll", "lost messages", "membership ended", "person deactivated"]
)
def test_a_question_whose_asker_lost_access_never_reaches_the_worker(cast, change):
    asked(cast, change)
    response = claim(cast, "draft_reply")
    assert response.json()["job"] is None and b"SYNTHETIC-PAYROLL-QUESTION" not in response.content
    with tenant_context(cast.A.id):
        assert set(AIJob.objects.filter(kind="draft_reply").values_list("status", flat=True)) == {"stale"}


def test_a_report_the_asker_may_not_open_is_left_out_of_a_draft_not_the_draft_dropped(cast, monkeypatch):
    restricted = report(cast.A, title="SYNTHETIC restricted", text="SYNTHETIC-RESTRICTED-REPORT-TEXT")
    send(
        cast,
        "admin",
        "SYNTHETIC report for payroll",
        document_id=str(restricted.document_id),
        required_right="payroll",
    )
    report(cast.A, title="SYNTHETIC open", text="SYNTHETIC-OPEN-REPORT-TEXT", period="2026-08")
    send(cast, "rep", "SYNTHETIC question about August")
    model = Model()
    run_worker(cast.worker_token, cast.A, ["draft_reply"], model, monkeypatch)
    given(not model.failures, "the worker ran without errors")
    assert len(model.calls) == 1
    given_to_model = json.dumps(model.calls[0][0], ensure_ascii=False)
    assert "SYNTHETIC-OPEN-REPORT-TEXT" in given_to_model
    assert "SYNTHETIC-RESTRICTED-REPORT-TEXT" not in given_to_model


def test_a_draft_reads_no_report_for_an_asker_without_the_reports_right(cast, monkeypatch):
    """The draft chose reports by each report's own right alone. A person with `payroll` and
    without `reports` opens no report in the app, and the model was given the payroll report's words for the answer
    to them."""
    report(cast.A, title="SYNTHETIC payroll", right="payroll", text="SYNTHETIC-PAYROLL-REPORT-TEXT")
    set_rights(cast, "rep", ["messages", "payroll"])
    send(cast, "rep", "SYNTHETIC question about payroll")
    model = Model()
    run_worker(cast.worker_token, cast.A, ["draft_reply"], model, monkeypatch)
    given(not model.failures, "the worker ran without errors")
    assert len(model.calls) == 1
    assert "SYNTHETIC-PAYROLL-REPORT-TEXT" not in json.dumps(model.calls[0][0], ensure_ascii=False)
    set_rights(
        cast, "rep", ["messages", "payroll", "reports"]
    )  # with both rights the report is read, as before
    send(cast, "rep", "SYNTHETIC second question about payroll")
    model = Model()
    run_worker(cast.worker_token, cast.A, ["draft_reply"], model, monkeypatch)
    given(not model.failures, "the worker ran without errors")
    assert "SYNTHETIC-PAYROLL-REPORT-TEXT" in json.dumps(model.calls[-1][0], ensure_ascii=False)


def test_an_answer_the_office_withdrew_never_reaches_the_model_again(cast, monkeypatch):
    for title in ("SYNTHETIC-KEPT-ANSWER", "SYNTHETIC-WITHDRAWN-ANSWER"):
        assert (
            post(cast, "admin", "office/knowledge/", {"title": title, "body": title + " text"}).status_code
            == 201
        )
    send(cast, "owner_a", "SYNTHETIC question before")  # its draft job was built with both answers
    with tenant_context(cast.A.id):
        withdrawn = KnowledgeItem.objects.get(title="SYNTHETIC-WITHDRAWN-ANSWER").id
    assert post(cast, "admin", f"office/knowledge/{withdrawn}/withdraw/").status_code == 200
    shown = page(cast, "admin", "office/admin/").content.decode()
    assert "SYNTHETIC-KEPT-ANSWER" in shown and "SYNTHETIC-WITHDRAWN-ANSWER" not in shown
    send(cast, "owner_a", "SYNTHETIC question after")
    model = Model()
    for _ in range(2):
        run_worker(cast.worker_token, cast.A, ["draft_reply"], model, monkeypatch)
    given(not model.failures, "the worker ran without errors")
    given_to_model = json.dumps([data for data, _contract in model.calls], ensure_ascii=False)
    assert len(model.calls) == 1 and "SYNTHETIC-KEPT-ANSWER text" in given_to_model
    assert "SYNTHETIC-WITHDRAWN-ANSWER text" not in given_to_model
    with tenant_context(cast.A.id):
        assert bytes(KnowledgeItem.objects.get(id=withdrawn).body_enc) == b""


# EGRESS-04: a voice copy speaks only the words released, while they stand -----------------------------------------


def voiced_reply(cast):
    flags(cast, voice_replies=True)
    return send(
        cast, "admin", "SYNTHETIC-RELEASED-REPLY", reply_to=send(cast, "owner_a", "SYNTHETIC question")
    )


def test_a_voice_copy_gets_exactly_the_released_words(cast):
    voiced_reply(cast)
    job = claim(cast, "voice_reply").json()["job"]
    assert job and job["input"] == {"text": "SYNTHETIC-RELEASED-REPLY"}


@pytest.mark.parametrize("change", ["its 30 days ended", "its words changed"])
def test_a_voice_copy_of_a_reply_no_longer_as_released_never_leaves(cast, change):
    reply = voiced_reply(cast)
    with tenant_context(cast.A.id):
        if change == "its 30 days ended":
            Message.objects.filter(id=reply).update(purged_at=timezone.now())
        else:
            Message.objects.filter(id=reply).update(
                body_enc=encrypt_text("SYNTHETIC other words", "message", cast.A.id, reply)
            )
    response = claim(cast, "voice_reply")
    assert response.json()["job"] is None and b"SYNTHETIC-RELEASED-REPLY" not in response.content


def test_paused_ai_releases_no_job(cast):
    voiced_reply(cast)
    flags(cast, ai_paused=True)
    assert claim(cast, "voice_reply", "draft_reply").json()["job"] is None


# EGRESS-05: OpenRouter only through the approved zero-retention providers, in the configured region --------------

POLICY = {
    "zdr": True,
    "data_collection": "deny",
    "order": ["SyntheticA", "SyntheticB"],
    "only": ["SyntheticA", "SyntheticB"],
    "allow_fallbacks": False,
}


class Wire:
    """Stands in for httpx.Client: keeps every request and answers as OpenRouter would."""

    def __init__(self):
        self.requests = []

    def __call__(self, *args, **kwargs):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def post(self, url, json=None, headers=None, **kwargs):  # noqa: A002 - httpx's own name
        self.requests.append((url, json))
        answer = (
            {"text": "Συνθετική μεταγραφή"}
            if url.endswith("/audio/transcriptions")
            else {
                "choices": [{"message": {"content": '{"approved": true}'}}],
                "model": "synthetic/model",
                "provider": "SyntheticA",
            }
        )
        return _Answer(answer)

    def stream(self, method, url, json=None, headers=None, **kwargs):  # noqa: A002
        self.requests.append((url, json))
        return _Answer({}, audio=b"ID3-synthetic-audio")


class _Answer:
    def __init__(self, body, audio=None):
        self.body, self.audio = body, audio
        self.headers = {"content-type": "audio/mpeg" if audio else "application/json"}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def raise_for_status(self):
        return None

    def json(self):
        return self.body

    def iter_bytes(self, size):
        yield self.audio


@pytest.fixture
def wire(monkeypatch, tmp_path):
    import httpx

    key = tmp_path / "openrouter-key"
    key.write_text("synthetic-not-a-key", encoding="utf-8")
    for name, value in {
        "LLM_BACKENDS": "openrouter",
        "STT_BACKENDS": "openrouter",
        "TTS_BACKENDS": "openrouter",
        "OPENROUTER_PROVIDERS": "SyntheticA, SyntheticB",
        "OPENROUTER_REGION": "eu",
        "OPENROUTER_MODEL": "synthetic/model",
        "OPENROUTER_KEY_FILE": str(key),
    }.items():
        monkeypatch.setenv(name, value)
    fake = Wire()
    monkeypatch.setattr(httpx, "Client", fake)
    return fake


def every_call(wire, tmp_path, monkeypatch):
    """Text, transcription and speech, each through OpenRouter once."""
    from dgx import backends, speech

    monkeypatch.setattr(speech, "_wav", lambda path, temp: (path, "wav"))
    backends.complete("SYNTHETIC system", '{"approved":true}', {"text": "SYNTHETIC"})
    voice = tmp_path / "voice.wav"
    voice.write_bytes(b"RIFF-synthetic")
    speech.transcribe(voice, "audio/wav", tmp_path)
    speech.speak("Συνθετικό κείμενο", tmp_path)


def test_every_openrouter_call_goes_only_to_approved_zero_retention_providers_in_the_eu(
    wire, tmp_path, monkeypatch
):
    every_call(wire, tmp_path, monkeypatch)
    assert len(wire.requests) == 3
    for url, body in wire.requests:
        assert url.startswith("https://eu.openrouter.ai/api/v1/")
        assert {k: v for k, v in body["provider"].items() if k != "require_parameters"} == POLICY


@pytest.mark.parametrize(
    "setting,value",
    [("OPENROUTER_PROVIDERS", ""), ("OPENROUTER_PROVIDERS", " , "), ("OPENROUTER_REGION", "europe")],
)
def test_without_the_approved_list_or_with_a_mistyped_region_nothing_is_sent(
    wire, tmp_path, monkeypatch, setting, value
):
    from dgx import backends, speech

    monkeypatch.setenv(setting, value)
    monkeypatch.setattr(speech, "_wav", lambda path, temp: (path, "wav"))
    voice = tmp_path / "voice.wav"
    voice.write_bytes(b"RIFF-synthetic")
    with pytest.raises(RuntimeError):
        backends.complete("SYNTHETIC system", '{"approved":true}', {"text": "SYNTHETIC"})
    with pytest.raises(RuntimeError):
        speech.transcribe(voice, "audio/wav", tmp_path)
    with pytest.raises(RuntimeError):
        speech.speak("Συνθετικό κείμενο", tmp_path)
    assert wire.requests == []


def test_a_job_lost_meanwhile_sends_nothing_more(wire, tmp_path, monkeypatch):
    """Once the hub refuses a job's heartbeat (the AI paused), no fallback is asked and no speech leaves."""
    import threading
    from dgx import backends, speech

    lost, asked = threading.Event(), []

    def failing(system, contract, data):
        asked.append("claude_cli")
        lost.set()
        raise backends.BackendFailed("synthetic outage")

    monkeypatch.setenv("LLM_BACKENDS", "claude_cli,openrouter")
    monkeypatch.setitem(backends.BACKENDS, "claude_cli", failing)
    monkeypatch.setattr(speech, "_wav", lambda path, temp: (path, "wav"))
    voice = tmp_path / "voice.wav"
    voice.write_bytes(b"RIFF-synthetic")
    for call in (
        lambda: backends.complete("s", "{}", {}, lost),
        lambda: speech.transcribe(voice, "audio/wav", tmp_path, lost),
        lambda: speech.speak("Συνθετικό κείμενο", tmp_path, lost),
    ):
        with pytest.raises(RuntimeError):
            call()
    assert asked == ["claude_cli"] and wire.requests == []


def test_a_job_lost_during_one_transcription_model_asks_no_other(wire, tmp_path, monkeypatch):
    """Transcription asks OpenRouter's models in turn, each for up to four minutes; once the job is lost, none
    after the one that was asking."""
    import threading
    import httpx
    from dgx import speech

    lost = threading.Event()

    def outage(url, json=None, headers=None, **kwargs):  # noqa: A002 - httpx's own name
        wire.requests.append((url, json))
        lost.set()
        raise httpx.ConnectError("synthetic outage")

    monkeypatch.setattr(wire, "post", outage)
    monkeypatch.setattr(speech, "_wav", lambda path, temp: (path, "wav"))
    voice = tmp_path / "voice.wav"
    voice.write_bytes(b"RIFF-synthetic")
    with pytest.raises(RuntimeError):
        speech.transcribe(voice, "audio/wav", tmp_path, lost)
    assert len(wire.requests) == 1


def test_an_answer_is_never_asked_again_of_another_backend(monkeypatch):
    from dgx import backends

    asked = []

    def first(system, contract, data):
        asked.append("claude_cli")
        return {"approved": False}, "synthetic-first"

    def second(system, contract, data):
        asked.append("openrouter")
        return {"approved": True}, "synthetic-second"

    monkeypatch.setenv("LLM_BACKENDS", "claude_cli,openrouter")
    monkeypatch.setitem(backends.BACKENDS, "claude_cli", first)
    monkeypatch.setitem(backends.BACKENDS, "openrouter", second)
    assert backends.complete("s", "{}", {}) == ({"approved": False}, "synthetic-first") and asked == [
        "claude_cli"
    ]

    def failing(system, contract, data):
        asked.append("claude_cli")
        raise backends.BackendFailed("synthetic outage")

    monkeypatch.setitem(backends.BACKENDS, "claude_cli", failing)
    asked.clear()
    assert backends.complete("s", "{}", {})[0] == {"approved": True} and asked == ["claude_cli", "openrouter"]


def test_speech_supports_dedicated_fail_closed_provider_allowlists_and_records_serving_provider(
    wire, tmp_path, monkeypatch
):
    """Audio endpoints may use dedicated ZDR provider allowlists separate from text
    OPENROUTER_PROVIDERS; explicitly empty audio allowlists fail closed and never fall back to text providers."""
    from dgx import backends, speech

    monkeypatch.setattr(speech, "_wav", lambda path, temp: (path, "wav"))
    monkeypatch.setenv("OPENROUTER_STT_PROVIDERS", "AudioSttA")
    monkeypatch.setenv("OPENROUTER_TTS_PROVIDERS", "AudioTtsA")

    # Wire returns serving provider in transcription JSON and TTS response header.
    orig_post = wire.post
    orig_stream = wire.stream

    def post_with_provider(url, json=None, headers=None, **kwargs):
        ans = orig_post(url, json=json, headers=headers, **kwargs)
        if url.endswith("/audio/transcriptions"):
            ans.body["provider"] = "AudioSttA"
        return ans

    def stream_with_provider(method, url, json=None, headers=None, **kwargs):
        ans = orig_stream(method, url, json=json, headers=headers, **kwargs)
        ans.headers["x-openrouter-provider"] = "AudioTtsA"
        return ans

    monkeypatch.setattr(wire, "post", post_with_provider)
    monkeypatch.setattr(wire, "stream", stream_with_provider)

    voice = tmp_path / "voice.wav"
    voice.write_bytes(b"RIFF-synthetic")
    backends.complete("SYNTHETIC system", '{"approved":true}', {"text": "SYNTHETIC"})
    _text, stt_label = speech.transcribe(voice, "audio/wav", tmp_path)
    _file, _mime, tts_label = speech.speak("Συνθετικό κείμενο", tmp_path)

    assert len(wire.requests) == 3
    assert wire.requests[0][1]["provider"]["only"] == ["SyntheticA", "SyntheticB"]
    assert wire.requests[1][1]["provider"] == {
        "zdr": True,
        "data_collection": "deny",
        "order": ["AudioSttA"],
        "only": ["AudioSttA"],
        "allow_fallbacks": False,
    }
    assert wire.requests[2][1]["provider"] == {
        "zdr": True,
        "data_collection": "deny",
        "order": ["AudioTtsA"],
        "only": ["AudioTtsA"],
        "allow_fallbacks": False,
    }
    assert stt_label.endswith("@AudioSttA")
    assert tts_label.endswith("@AudioTtsA")

    # Explicitly blank audio provider allowlist fails closed without falling back to OPENROUTER_PROVIDERS.
    wire.requests.clear()
    monkeypatch.setenv("OPENROUTER_STT_PROVIDERS", " , ")
    monkeypatch.setenv("OPENROUTER_TTS_PROVIDERS", "")
    with pytest.raises(RuntimeError):
        speech.transcribe(voice, "audio/wav", tmp_path)
    with pytest.raises(RuntimeError):
        speech.speak("Συνθετικό κείμενο", tmp_path)
    assert wire.requests == []
    # Text still works under OPENROUTER_PROVIDERS.
    assert backends.complete("SYNTHETIC system", '{"approved":true}', {"text": "SYNTHETIC"})[0] == {
        "approved": True
    }
    assert len(wire.requests) == 1


def test_the_setup_files_switch_on_no_ai():
    """An installation has AI only when its office asks for it: no file it is set up with names a service or a
    piece."""
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    files = [p for p in (root / "deploy").rglob("*") if p.is_file() and "node_modules" not in p.parts]
    files += [root / "docker-compose.yml", root / "dgx" / ".env.example", root / "tools" / "init_local.py"]
    found = []
    for path in files:
        text = path.read_text(encoding="utf-8", errors="ignore")
        for name, value in re.findall(
            r"\b((?:LLM|STT|TTS)_BACKENDS|AI_KINDS|WORKER_KINDS)\W{1,4}([a-z_, ]*)", text
        ):
            found.append((path.name, name, value.strip()))
    assert (".env.example", "WORKER_KINDS", "") in found  # the scan reads the file that sets a worker up
    assert [row for row in found if row[2] not in {"", "none"}] == []


def test_the_legal_pages_say_whose_office_it_is_and_which_ai_pieces_run(client, settings):
    """The pages speak only of what this installation does: every piece that runs is named on the privacy page with who
    runs it, none that does not, and an installation without AI says that it has none."""
    import re

    settings.INSTALLATION = {
        **settings.INSTALLATION,
        "legal_name": "SYNTHETIC ΛΟΓΙΣΤΙΚΗ Ε.Ε.",
        "email": "office@example.test",
        "hosting": "SYNTHETIC host, Ελλάδα",
        "ai_providers": "SYNTHETIC AI, ΕΕ",
    }

    def shown(kinds):
        settings.AI_KINDS = frozenset(kinds)
        pages = [client.get(f"/{name}/").content.decode() for name in ("privacy", "terms", "security")]
        return pages, set(re.search(r'data-ai-active="([a-z_ ]*)"', pages[0]).group(1).split())

    pages, active = shown(())
    assert active == set() and all("δεν χρησιμοποιεί τεχνητή νοημοσύνη" in page for page in pages)
    assert not any("SYNTHETIC AI" in page for page in pages)
    assert all("SYNTHETIC ΛΟΓΙΣΤΙΚΗ Ε.Ε." in page for page in pages[:2]) and "office@example.test" in pages[0]
    pages, active = shown(settings.AI_PIECES)
    assert active == set(settings.AI_PIECES) and "SYNTHETIC AI, ΕΕ" in pages[0]
    assert not any("δεν χρησιμοποιεί τεχνητή νοημοσύνη" in page for page in pages)
    said = {
        "publication_check": "Όταν το γραφείο ετοιμάζει ένα έγγραφο",
        "draft_reply": "Προσχέδιο απάντησης",
        "transcribe": "Μετατροπή ηχογράφησης",
        "match_update": "Αντιστοίχιση ενημερώσεων",
        "narrate": "αφήγηση ή βίντεο",
        "video": "αφήγηση ή βίντεο",
        "voice_reply": "Ηχητική εκδοχή",
    }
    assert set(said) == set(settings.AI_PIECES)  # a new piece gets its words here and on the page
    for piece, words in said.items():
        (privacy, *_rest), _active = shown((piece,))
        assert words in privacy and not any(
            other in privacy for other in set(said.values()) - {words, "Ηχητική εκδοχή", "αφήγηση ή βίντεο"}
        ), piece


def test_an_installations_own_legal_text_takes_the_place_of_the_one_here(tmp_path):
    """LOCAL_TEMPLATES: the office's lawyer writes privacy.html and terms.html; the code stays as it is."""
    import os
    import subprocess
    import sys
    from pathlib import Path

    (tmp_path / "privacy.html").write_text("SYNTHETIC δικό μας κείμενο", encoding="utf-8")
    asked = (
        "import django; django.setup(); from django.template.loader import render_to_string as r;"
        "import sys; sys.stdout.reconfigure(encoding='utf-8'); print(r('privacy.html'))"
    )
    shown = subprocess.run(
        [sys.executable, "-c", asked],
        env={**os.environ, "LOCAL_TEMPLATES": str(tmp_path), "DJANGO_SETTINGS_MODULE": "config.settings"},
        cwd=Path(__file__).resolve().parents[2],
        capture_output=True,
        encoding="utf-8",
    )
    assert shown.returncode == 0 and shown.stdout.strip() == "SYNTHETIC δικό μας κείμενο", shown.stderr
