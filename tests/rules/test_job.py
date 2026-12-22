"""JOB-02..06: slow work stays outside transactions, a retry has one effect, a worker needs its own live lease, a send
that may have happened is never repeated by itself, and delivery evidence only moves forward. Then the cost witnesses:
work a poll or a page repeats for nothing."""

import hashlib
import io
import json
import os
import re
import uuid
from datetime import timedelta
import httpx
import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from core.runtime import encrypt_text
from core.tenancy import _scope, tenant_context
from apps.ai_jobs.models import AIJob
from apps.ai_jobs.services import source_current
from apps.audit.services import lock_audit_chain
from apps.businesses.services import raise_alert, scan_for_alerts
from apps.messaging.models import Message, Task
from apps.notifications.channels import DeliveryResult
from apps.notifications.models import Notification, NotificationAttempt
from apps.notifications.services import mark_ambiguous_sends, notify, opened
from apps.notifications.tasks import deliver_business
from apps.publishing.models import Submission
from tests.support import world
from tests.support.acts import flags, page, post, send
from tests.support.ceremony import JSON
from tests.support.content import Office, report, stored
from tests.support.defects import given
from tests.support.outbox import deliver
from tools import watched_folder


# JOB-02: slow work outside the database transaction ----------------------------------------------------------------


@pytest.fixture
def reads(monkeypatch):
    """The tenant scope in force at each read of stored bytes (None: no tenant transaction open)."""
    from apps.documents import services, storage

    seen, real = [], storage.read_object

    def read(doc):
        seen.append(_scope.get())
        return real(doc)

    monkeypatch.setattr(storage, "read_object", read)
    monkeypatch.setattr(services, "read_object", read)
    return seen


def test_a_download_reads_the_bytes_between_its_transactions(cast, reads):
    version = report(cast.A)
    response = cast.client("rep").get(
        cast.page(cast.A, f"documents/{version.document_id}/download/"), headers=JSON
    )
    assert response.status_code == 200 and reads == [None]


def test_a_data_export_reads_the_files_outside_its_transaction(cast, reads, tmp_path):
    stored(cast.A, "SYNTHETIC-upload.txt", b"SYNTHETIC upload", uploaded_by=cast.owner_a)
    call_command(
        "export_person_data",
        business=str(cast.A.id),
        email=cast.owner_a.email,
        out=str(tmp_path / "export.zip"),
        stdout=io.StringIO(),
    )
    given(reads, "the export read the person's file")
    assert reads == [None] * len(reads)


# JOB-03: one logical effect per request ------------------------------------------------------------------------


def question(cast, body="SYNTHETIC question", reference="synthetic-reference-1"):
    return post(cast, "rep", "messages/send/", {"body": body, "client_reference": reference})


def effects(cast):
    with tenant_context(cast.A.id):
        return (
            Message.objects.count(),
            Task.objects.count(),
            AIJob.objects.count(),
            Notification.objects.filter(event_key__startswith="message:").count(),
        )


def test_a_retried_message_is_one_message_one_task_one_notice_and_one_draft(cast):
    first = question(cast)
    assert first.status_code == 201
    before = effects(cast)
    again = question(cast)
    assert (
        again.status_code in (200, 201)
        and again.json()["id"] == first.json()["id"]
        and effects(cast) == before
    )


def test_a_reference_reused_for_other_words_is_refused(cast):
    assert question(cast).status_code == 201
    other = question(cast, "SYNTHETIC different question")
    assert other.status_code == 409 and other.json()["error"] == "message_idempotency_conflict"


def test_a_retry_is_recognised_after_a_later_message_restricted_its_file(cast):
    """A later payroll message carrying the same file made the identical retry a conflict. The file is the
    owner's own: a client's person attaches only a file they sent."""
    own = stored(cast.A, "invoice-2026-09.txt", source="client", uploaded_by=cast.owner_a)
    sent = {
        "body": "SYNTHETIC see the file",
        "document_id": str(own.id),
        "client_reference": "synthetic-reference-2",
    }
    first = post(cast, "owner_a", "messages/send/", sent)
    given(first.status_code == 201, first.content)
    send(cast, "owner_a", "SYNTHETIC for payroll", document_id=str(own.id), required_right="payroll")
    again = post(cast, "owner_a", "messages/send/", sent)
    assert again.status_code in (200, 201) and again.json()["id"] == first.json()["id"]


def test_a_retry_is_recognised_after_the_relay_took_the_text(cast):
    first = question(cast).json()["id"]
    with tenant_context(cast.A.id):
        Message.objects.filter(id=first).update(
            body_enc=encrypt_text("", "message", cast.A.id, uuid.UUID(first)), purged_at=timezone.now()
        )
    before = effects(cast)
    again = question(cast)
    assert again.json()["id"] == first and effects(cast) == before


FORM = re.compile(r"<form\b[^>]*>.*?</form>", re.S)


def test_every_form_that_sends_a_message_names_its_submission(cast):
    version = report(cast.A)
    forms = [
        form
        for path in ("messages/", f"numbers/{version.id}/")
        for form in FORM.findall(page(cast, "rep", path).content.decode())
        if '/messages/send/"' in form
    ]
    given(len(forms) == 2, "the Messages page and the report page each offer a message form")
    for form in forms:  # the page's send code: pressed again after a lost answer, the same sending
        code = re.search(r'name="client_reference" value="([0-9a-f-]{36})"', form)
        assert code and uuid.UUID(code.group(1)), form[:200]


def test_an_import_key_is_one_submission_and_refuses_other_metadata(cast, jobs, monkeypatch):
    office = Office(cast, jobs, monkeypatch)
    raw = b"AFM 094000001 period 2026-09 synthetic report"
    meta = {"source_ref": "synthetic-source", "idempotency_key": "synthetic-key-1"}
    first = office.send(raw, **meta)

    def again(**changes):
        body = {
            "title": "SYNTHETIC monthly report",
            "period": "2026-09",
            "afm": cast.A.afm,
            "sha256": hashlib.sha256(raw).hexdigest(),
            **meta,
            **changes,
        }
        return Client(REMOTE_ADDR=world.random_ip()).post(
            f"/b/{cast.A.id}/api/import/",
            {"file": SimpleUploadedFile("report-2026-09.txt", raw), "metadata": json.dumps(body)},
            headers=world.worker_headers(office.token),
        )

    repeated = again()
    assert repeated.status_code == 200 and repeated.json() == {
        "id": first,
        "status": repeated.json()["status"],
        "created": False,
    }
    for changes in (
        {"title": "SYNTHETIC other title"},
        {"period": "2026-08"},
        {"source_ref": "synthetic-other"},
    ):
        refused = again(**changes)
        assert refused.status_code == 409 and refused.json()["error"] == "idempotency_conflict", changes
    with tenant_context(cast.A.id):
        assert Submission.objects.count() == 1


@pytest.mark.parametrize("changes", [{"source_ref": "s" * 161}, {"idempotency_key": "k" * 181}])
def test_import_metadata_longer_than_its_columns_is_refused_not_a_server_error(
    cast, jobs, monkeypatch, changes
):
    """A source reference or an import key longer than the column that keeps it was a server error."""
    office = Office(cast, jobs, monkeypatch)
    raw = b"AFM 094000001 period 2026-09 synthetic report"
    body = {
        "title": "SYNTHETIC monthly report",
        "source_ref": "synthetic-source",
        "period": "2026-09",
        "afm": cast.A.afm,
        "sha256": hashlib.sha256(raw).hexdigest(),
        "idempotency_key": "synthetic-key",
        **changes,
    }
    refused = Client(REMOTE_ADDR=world.random_ip()).post(
        f"/b/{cast.A.id}/api/import/",
        {"file": SimpleUploadedFile("report-2026-09.txt", raw), "metadata": json.dumps(body)},
        headers=world.worker_headers(office.token),
    )
    assert refused.status_code == 400 and refused.json()["error"] == "invalid_publication_metadata"


class Hub:
    """Stands in for the import endpoint behind the office's folder tool: keeps what each request carried."""

    def __init__(self):
        self.sent = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def post(self, url, headers, data, files):
        self.sent.append((json.loads(data["metadata"]), files["file"][1]))
        return self

    def raise_for_status(self):
        pass

    def json(self):
        return {"id": str(uuid.uuid4()), "status": "awaiting_ai"}


def bundle(folder, title="SYNTHETIC payroll", key="synthetic-key-1", body=b"%PDF-1.7 synthetic report"):
    """An export folder as the office's program leaves it: the file, its manifest, then READY."""
    folder.mkdir(exist_ok=True)
    (folder / "report.pdf").write_bytes(body)
    metadata = {
        "title": title,
        "source_ref": "synthetic-source",
        "period": "2026-09",
        "afm": "094000001",
        "sha256": hashlib.sha256(body).hexdigest(),
        "idempotency_key": key,
    }
    (folder / "manifest.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "business_id": str(uuid.UUID(int=1)),
                "bundle_id": str(uuid.UUID(int=2)),
                "publications": [{"file": "report.pdf", "metadata": metadata}],
            }
        ),
        encoding="utf-8",
    )
    (folder / "READY").write_text("")
    return folder


def hand_over(folder, hub, state):
    return watched_folder.deliver(folder, "https://portal.invalid", "synthetic-token", state, hub)


def test_a_folder_bundle_corrected_after_delivery_is_sent_again(tmp_path):
    hub, folder = Hub(), bundle(tmp_path / "bundle")
    hand_over(folder, hub, tmp_path / "state")
    hand_over(folder, hub, tmp_path / "state")
    given(len(hub.sent) == 1, "a delivered bundle is not uploaded again")
    bundle(
        folder, title="SYNTHETIC payroll, corrected", key="synthetic-key-2"
    )  # the same file, its title fixed
    hand_over(folder, hub, tmp_path / "state")
    assert [metadata["title"] for metadata, _raw in hub.sent] == [
        "SYNTHETIC payroll",
        "SYNTHETIC payroll, corrected",
    ]


def test_a_bundle_stopped_midway_sends_the_same_file_for_its_second_shelf_on_the_next_look(tmp_path):
    """The receipt matched what went by file name and bytes, so after a stop between a report for the folder
    and the same report for the bank, the bank's delivery was taken as done and never went."""
    folder = bundle(tmp_path / "two")
    body = (folder / "report.pdf").read_bytes()
    (folder / "bank").mkdir()
    (folder / "bank" / "report.pdf").write_bytes(body)
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    first = manifest["publications"][0]
    manifest["publications"].append(
        {
            "file": "bank/report.pdf",
            "metadata": {**first["metadata"], "category": "bank", "idempotency_key": "bank-copy"},
        }
    )
    (folder / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    class Stops(Hub):
        def post(self, url, headers, data, files):
            if self.sent:
                raise httpx.ConnectError("synthetic stop")
            return super().post(url, headers, data, files)

    with pytest.raises(httpx.ConnectError):
        hand_over(folder, Stops(), tmp_path / "state")
    hub = Hub()
    hand_over(folder, hub, tmp_path / "state")
    assert [metadata.get("category") for metadata, _raw in hub.sent] == ["bank"]


def test_a_delivered_bundle_is_not_read_again_while_its_folder_is_unchanged(tmp_path, monkeypatch):
    """Every 15 seconds each delivered bundle was read and hashed whole."""
    hub, folder = Hub(), bundle(tmp_path / "bundle")
    hand_over(folder, hub, tmp_path / "state")
    read, snapshot = [], watched_folder.snapshot
    monkeypatch.setattr(
        watched_folder, "snapshot", lambda source: read.append(source.name) or snapshot(source)
    )
    hand_over(folder, hub, tmp_path / "state")
    assert read == [] and len(hub.sent) == 1
    os.utime(
        folder / "report.pdf", ns=(1, 1)
    )  # the same bytes, touched: read and checked again, never sent again
    hand_over(folder, hub, tmp_path / "state")
    hand_over(folder, hub, tmp_path / "state")
    assert read == ["report.pdf"] and len(hub.sent) == 1


def test_a_folder_file_is_read_only_up_to_the_limit_and_sent_as_it_was_checked(tmp_path, monkeypatch):
    monkeypatch.setattr(watched_folder, "LIMIT", 8)
    with pytest.raises(ValueError, match="limit"):
        watched_folder.load_bundle(bundle(tmp_path / "large"))
    monkeypatch.undo()
    hub, folder, checked = Hub(), bundle(tmp_path / "changed"), watched_folder.load_bundle

    def then_rewritten(directory):  # the export rewrites the file between the check and the upload
        found = checked(directory)
        (folder / "report.pdf").write_bytes(b"%PDF-1.7 another report")
        return found

    monkeypatch.setattr(watched_folder, "load_bundle", then_rewritten)
    with pytest.raises(ValueError, match="changed"):
        hand_over(folder, hub, tmp_path / "state")
    assert hub.sent == []


def test_repeated_sweeps_offer_the_same_work_under_one_lock(cast, jobs):
    from apps.documents.models import Document
    from apps.notifications.models import Notification
    from apps.notifications.services import notify

    call_command("sweep", business=[str(cast.A.id)], stdout=io.StringIO(), stderr=io.StringIO())
    # Nothing waits to be sent: the courier is not offered this client at all.
    given(
        "deliver_business" not in {jobs.short(task) for task, _lock, _kw in jobs.waiting},
        "no courier for nothing",
    )
    jobs.waiting.clear()
    stored(cast.A, scan_state="quarantined")
    with tenant_context(cast.A.id):
        Document.objects.update(updated_at=timezone.now() - timedelta(minutes=10))
        notify(cast.owner_a, "synthetic:waiting", "SYNTHETIC", f"/b/{cast.A.id}/", channels=["email"])
        Notification.objects.filter(event_key="synthetic:waiting").update(
            available_at=timezone.now() - timedelta(minutes=1)
        )
    for _ in range(2):
        errors = io.StringIO()
        call_command("sweep", business=[str(cast.A.id)], stdout=io.StringIO(), stderr=errors)
        given(not errors.getvalue(), errors.getvalue())
    offered = [(jobs.short(task), lock) for task, lock, _kw in jobs.waiting]
    given(
        {"scan_document", "deliver_business"} <= {name for name, _lock in offered},
        "the sweep offered both kinds",
    )
    assert all(lock for _name, lock in offered)
    assert offered[: len(offered) // 2] == offered[len(offered) // 2 :]


def test_the_hourly_sweep_forgets_sign_in_state_that_ended(cast, jobs):
    from django.contrib.sessions.models import Session
    from apps.accounts.models import RateBucket

    long_ago, later = timezone.now() - timedelta(days=2), timezone.now() + timedelta(hours=1)
    Session.objects.create(session_key="synthetic-ended", session_data="", expire_date=long_ago)
    Session.objects.create(session_key="synthetic-live", session_data="", expire_date=later)
    RateBucket.objects.create(key="synthetic-ended", reset_at=long_ago)
    RateBucket.objects.create(key="synthetic-live", reset_at=later)
    call_command("sweep", business=[str(cast.A.id)], stdout=io.StringIO(), stderr=io.StringIO())
    assert set(Session.objects.values_list("session_key", flat=True)) >= {"synthetic-live"}
    assert not Session.objects.filter(session_key="synthetic-ended").exists()
    assert list(RateBucket.objects.filter(key__startswith="synthetic").values_list("key", flat=True)) == [
        "synthetic-live"
    ]


# JOB-04: a worker's own live lease -------------------------------------------------------------------------------


def worker(token, cast, path, data=None, business=None):
    return Client(REMOTE_ADDR="127.0.0.1").post(
        cast.page(business or cast.A, path),
        data or {},
        content_type="application/json",
        headers=world.worker_headers(token),
    )


@pytest.fixture
def leased(cast):
    """A draft job for the rep's question, claimed by the cast's worker: (job id, lease)."""
    send(cast, "rep", "SYNTHETIC question")
    job = worker(cast.worker_token, cast, "internal/jobs/claim/", {"kinds": ["draft_reply"]}).json()["job"]
    given(job and job["kind"] == "draft_reply", "the worker holds the draft job")
    return job["id"], job["lease"]


def result(token, cast, job_id, lease, business=None):
    return worker(
        token,
        cast,
        f"internal/jobs/{job_id}/result/",
        {"lease": lease, "result": {"text": "SYNTHETIC draft", "sources": []}, "model": "synthetic"},
        business,
    )


def test_a_result_needs_the_lease_its_worker_was_given(cast, leased):
    job_id, lease = leased
    other = world.service_key([cast.A.id], ["worker:claim"])[1]
    assert result(other, cast, job_id, lease).json()["error"] == "invalid_lease"
    assert (
        result(cast.worker_token, cast, job_id, "synthetic-not-the-lease").json()["error"] == "invalid_lease"
    )
    assert result(cast.worker_token, cast, job_id, lease).json() == {"status": "applied"}


def test_a_lease_that_ran_out_takes_no_result_and_the_job_goes_back_to_the_queue(cast, leased):
    job_id, lease = leased
    with tenant_context(cast.A.id):
        AIJob.objects.filter(id=job_id).update(lease_until=timezone.now() - timedelta(seconds=1))
    assert result(cast.worker_token, cast, job_id, lease).status_code == 409
    again = worker(cast.worker_token, cast, "internal/jobs/claim/", {"kinds": ["draft_reply"]}).json()["job"]
    assert again["id"] == job_id and again["lease"] != lease


def test_a_worker_of_one_business_reaches_no_other(cast, leased):
    job_id, lease = leased
    assert result(cast.worker_token, cast, job_id, lease, business=cast.B).status_code == 404
    elsewhere = world.service_key([cast.B.id], ["worker:claim"])[1]
    assert result(elsewhere, cast, job_id, lease).status_code == 404


def test_pausing_ai_stops_a_held_job_at_once(cast, leased):
    job_id, lease = leased
    flags(cast, ai_paused=True)
    assert (
        worker(cast.worker_token, cast, f"internal/jobs/{job_id}/heartbeat/", {"lease": lease}).status_code
        == 423
    )
    assert result(cast.worker_token, cast, job_id, lease).status_code == 423
    send(cast, "owner_a", "SYNTHETIC another question")
    assert worker(cast.worker_token, cast, "internal/jobs/claim/", {"kinds": ["draft_reply"]}).json() == {
        "job": None
    }


def test_a_worker_reads_only_the_files_its_job_names(cast, leased):
    job_id, lease = leased
    other = stored(cast.A, "SYNTHETIC-other.txt", b"SYNTHETIC other file")
    response = Client(REMOTE_ADDR="127.0.0.1").get(
        cast.page(cast.A, f"internal/jobs/{job_id}/documents/{other.id}/"),
        headers={**world.worker_headers(cast.worker_token), "X-Job-Lease": lease},
    )
    assert response.status_code == 404 and b"SYNTHETIC" not in response.content


def drafting(cast):
    """A question about a report, its task, and the draft job the worker holds: (task, job, report file id)."""
    report(cast.A)
    question = send(cast, "rep", "SYNTHETIC question")
    job = worker(cast.worker_token, cast, "internal/jobs/claim/", {"kinds": ["draft_reply"]}).json()["job"]
    given(job and job["kind"] == "draft_reply", "the worker holds the draft job")
    with tenant_context(cast.A.id):
        files = [key for key in AIJob.objects.get(id=job["id"]).source_snapshot if ":" not in key]
        task = Task.objects.get(message_id=question)
    given(files, "the draft reads a report file")
    return task, job, files[0]


def fetch(cast, job, file_id):
    return Client(REMOTE_ADDR="127.0.0.1").get(
        cast.page(cast.A, f"internal/jobs/{job['id']}/documents/{file_id}/"),
        headers={**world.worker_headers(cast.worker_token), "X-Job-Lease": job["lease"]},
    )


def test_a_question_the_office_finished_ends_its_draft_job_for_good(cast):
    """The worker still read the files of a question answered by hand, and an old form that reopened
    the task let the late draft through, and with an automatic topic its answer after the office's. An old form
    reopens nothing (test_office.py); a task reopened from a fresh page still revives no draft job."""
    from apps.messaging.models import DraftReply
    from tests.support.acts import task_form

    task, job, file_id = drafting(cast)
    with tenant_context(cast.A.id):
        Task.objects.filter(id=task.id).update(status="closed")
    assert fetch(cast, job, file_id).status_code == 409  # the job is not wanted any more
    with tenant_context(cast.A.id):
        Task.objects.filter(id=task.id).update(status="in_progress")
    given(fetch(cast, job, file_id).status_code == 200, "an open question's job reads its files")
    assert (
        post(
            cast,
            "admin",
            f"office/tasks/{task.id}/assign/",
            task_form(cast, task, owner=cast.admin.pk, status="answered"),
        ).status_code
        == 200
    )
    assert (
        post(
            cast,
            "admin",
            f"office/tasks/{task.id}/assign/",  # reopened on purpose, from a page that shows it answered
            task_form(cast, task, owner=cast.admin.pk, status="in_progress"),
        ).status_code
        == 200
    )
    with tenant_context(cast.A.id):
        given(Task.objects.get(id=task.id).status == "in_progress", "the task is open again")
    assert fetch(cast, job, file_id).status_code == 409
    assert result(cast.worker_token, cast, job["id"], job["lease"]).status_code == 409
    with tenant_context(cast.A.id):
        assert AIJob.objects.get(id=job["id"]).status == "stale"
        assert not DraftReply.objects.filter(message_id=task.message_id).exists()


def test_a_worker_key_revoked_while_a_file_is_read_takes_no_bytes(cast, monkeypatch):
    """The key was checked when the last read began, not when it ended; a key revoked meanwhile got the file."""
    from apps.accounts.models import ServiceCredential
    from apps.ai_jobs import services

    _task, job, file_id = drafting(cast)
    original, calls = services.input_document, []

    def revoked_meanwhile(credential, *args):
        calls.append(credential.id)
        if len(calls) == 2:  # the release gate's own lookup: the key is revoked now
            ServiceCredential.objects.filter(id=credential.id).update(revoked_at=timezone.now())
        return original(credential, *args)

    monkeypatch.setattr(services, "input_document", revoked_meanwhile)
    fetched = fetch(cast, job, file_id)
    assert len(calls) == 2 and fetched.status_code == 401 and b"SYNTHETIC" not in fetched.content


# JOB-05 and JOB-06: a send that may have happened ------------------------------------------------------------------


class Smtp:
    """Stands in for the mail server behind send_email: keeps each delivery key and answers as told. `lost`: it took
    the message and the connection dropped before it said so; `crash`: the courier died after handing it over."""

    def __init__(self):
        self.keys, self.answer, self.during = [], "sent", None

    def __call__(self, address, text, key, expires=None):
        self.keys.append(key)
        if self.during:
            self.during()
        if self.answer == "lost":
            return DeliveryResult("unknown", error_code="smtp_outcome_unknown")
        if self.answer == "crash":
            raise RuntimeError("synthetic crash after the hand-over")
        if self.answer in ("refused", "gone"):  # the address refused for good; a push subscription that ended
            return DeliveryResult(
                "blocked", error_code="smtp_refused" if self.answer == "refused" else "destination_expired"
            )
        return DeliveryResult("sent", key)


@pytest.fixture
def smtp(monkeypatch):
    from apps.notifications import channels

    server = Smtp()
    monkeypatch.setattr(channels, "send_email", server)
    return server


def emailed(cast, key="synthetic:1"):
    with tenant_context(cast.A.id):
        notify(cast.owner_a, key, "Διαβάστε.", f"/b/{cast.A.id}/", channels=["email"])
        return Notification.objects.get(event_key=key)


def current(item):
    with tenant_context(item.business_id):
        return Notification.objects.get(id=item.id)


def due_again(item):
    with tenant_context(item.business_id):
        Notification.objects.filter(id=item.id).update(available_at=timezone.now() - timedelta(seconds=1))


@pytest.mark.parametrize("answer", ["lost", "crash"])
def test_a_send_whose_outcome_is_unknown_is_never_repeated_by_itself(cast, smtp, answer):
    smtp.answer = answer
    item = emailed(cast)
    deliver(cast, real=True)
    assert current(item).status == "unknown"
    smtp.answer = "sent"
    due_again(item)
    deliver(cast, real=True)
    assert smtp.keys == [str(item.id)] and current(item).status == "unknown"


def test_a_courier_that_died_mid_send_leaves_it_unknown_and_holds_nothing_back(cast, smtp):
    died, waiting = emailed(cast, "synthetic:1"), emailed(cast, "synthetic:2")
    with tenant_context(cast.A.id):
        Notification.objects.filter(id=died.id).update(
            lease_hash="synthetic-lease", attempt_count=1, lease_until=timezone.now() - timedelta(minutes=1)
        )
        NotificationAttempt.objects.create(notification_id=died.id, number=1, generation=1)
    deliver(cast, real=True)
    assert current(died).status == "unknown" and current(waiting).status == "sent"
    assert smtp.keys == [str(waiting.id)]


class Stopping:
    """The courier job's context: the deploy asks it to stop while its first send is in hand."""

    def __init__(self):
        self.asked = 0

    def should_abort(self):
        self.asked += 1
        return self.asked > 1


def test_a_courier_asked_to_stop_finishes_the_send_in_hand_and_starts_no_other(cast, smtp):
    first, second, third = (emailed(cast, f"synthetic:{n}") for n in range(3))
    deliver_business(Stopping(), business_id=str(cast.A.id))
    assert len(smtp.keys) == 1 and current(first).status == "sent"
    assert current(second).status == current(third).status == "queued"


def test_an_answer_after_the_lease_ran_out_is_kept_only_as_evidence(cast, smtp):
    item = emailed(cast)

    def lease_runs_out():  # the sweep, while the courier still waits for the mail server
        with tenant_context(cast.A.id):
            Notification.objects.filter(id=item.id).update(lease_until=timezone.now() - timedelta(seconds=1))
            mark_ambiguous_sends(timezone.now())

    smtp.during = lease_runs_out
    deliver(cast, real=True)
    assert current(item).status == "unknown"
    with tenant_context(cast.A.id):
        attempt = NotificationAttempt.objects.get(notification_id=item.id)
    assert attempt.status == "sent" and attempt.error_code == "sent:after_lease"


def test_a_confirmed_delivery_never_moves_back(cast, smtp):
    item = emailed(cast)
    deliver(cast, real=True)
    assert current(item).status == "sent"  # handed to the mail server is not delivered
    with tenant_context(cast.A.id):
        notify(cast.owner_a, "synthetic:2", "Διαβάστε.", f"/b/{cast.A.id}/", channels=["inapp"])
        shown = Notification.objects.get(event_key="synthetic:2")
    deliver(cast, real=True)
    assert current(shown).status == "delivered"  # in the app, stored is delivered
    with tenant_context(cast.A.id):
        opened(Notification.objects.filter(id=shown.id))
        Notification.objects.filter(id=shown.id).update(
            lease_hash="synthetic-lease", lease_until=timezone.now() - timedelta(seconds=1)
        )
        mark_ambiguous_sends(timezone.now())  # a stale lease found later is no evidence against the opening
    assert current(shown).status == "opened" and current(shown).opened_at


def test_a_resend_is_a_new_delivery_under_a_new_key_and_only_on_a_persons_word(cast, smtp):
    smtp.answer = "lost"
    item = emailed(cast)
    deliver(cast, real=True)
    with tenant_context(cast.A.id):
        lock_audit_chain()
        alert = raise_alert("delivery_unknown", "notification", item.id, "email")
    refused = post(cast, "admin", f"office/alerts/{alert.id}/act/", {"action": "resend"})
    assert refused.status_code == 400 and refused.json()["error"] == "note_required"
    assert (
        post(
            cast,
            "admin",
            f"office/alerts/{alert.id}/act/",
            {"action": "resend", "note": "SYNTHETIC: the client did not get it"},
        ).status_code
        == 200
    )
    smtp.answer = "sent"
    deliver(cast, real=True)
    assert smtp.keys == [str(item.id), f"{item.id}.g2"]
    assert current(item).status == "sent" and current(item).generation == 2


def test_a_notice_refused_for_good_waits_for_the_office_unless_its_destination_is_gone(cast, smtp):
    """An address the mail server refused left the notice "blocked": no alert, no resend, and the same event
    never made another. A push subscription that ended is no one's to act on."""
    smtp.answer = "gone"
    ended = emailed(cast, "synthetic:ended")
    deliver(cast, real=True)
    smtp.answer = "refused"
    item = emailed(cast)
    deliver(cast, real=True)
    assert (current(ended).status, current(item).status) == ("blocked", "undelivered")
    with tenant_context(cast.A.id):
        lock_audit_chain()
        raised = scan_for_alerts()
        attempt = NotificationAttempt.objects.get(notification_id=item.id)
    assert [(a.kind, a.subject_id) for a in raised] == [("delivery_undelivered", item.id)]
    assert (attempt.status, attempt.error_code) == (
        "blocked",
        "smtp_refused",
    )  # what the server said stays on record
    assert (
        post(
            cast,
            "admin",
            f"office/alerts/{raised[0].id}/act/",
            {"action": "resend", "note": "SYNTHETIC: the address was corrected"},
        ).status_code
        == 200
    )
    smtp.answer = "sent"
    deliver(cast, real=True)
    assert current(item).status == "sent" and current(item).generation == 2


class Mailhost:
    """A mail server under Django's real SMTP backend that fails at one step: its name or connection, STARTTLS not
    offered, refusing the recipient or the DATA (4xx later, 5xx for good), or the line or answer lost after DATA."""

    def __init__(self, fail):
        self.fail, self.sent = fail, []

    def __call__(self, host, port, timeout=None, **kw):
        assert timeout, "SMTP never waits forever"
        if self.fail == "connect":
            raise ConnectionRefusedError(111, "synthetic: refused")
        if self.fail == "dns":
            import socket

            raise socket.gaierror(-2, "synthetic: name not known")
        return self

    def starttls(self, **kw):
        if self.fail == "no_tls":
            import smtplib

            raise smtplib.SMTPNotSupportedError("synthetic: STARTTLS not offered")
        return 220, b"ok"

    def sendmail(self, sender, recipients, message, *a, **kw):
        import smtplib

        refusals = {
            "rcpt_450": smtplib.SMTPRecipientsRefused({recipients[0]: (450, b"synthetic: busy")}),
            "rcpt_550": smtplib.SMTPRecipientsRefused({recipients[0]: (550, b"synthetic: no such user")}),
            "data_451": smtplib.SMTPDataError(451, b"synthetic: try later"),
            "data_554": smtplib.SMTPDataError(554, b"synthetic: refused"),
            "drop": smtplib.SMTPServerDisconnected("synthetic: line lost during DATA"),
            "timeout": TimeoutError("synthetic: no answer after DATA"),
        }
        if self.fail in refusals:
            raise refusals[self.fail]
        self.sent.append(message)
        return {}

    def quit(self):
        return 221, b"bye"

    def close(self):
        pass


@pytest.mark.parametrize(
    "fail, outcome",
    [
        (None, ("sent", "")),
        ("connect", ("failed", "smtp_connect_failed")),
        ("dns", ("failed", "smtp_connect_failed")),
        ("no_tls", ("blocked", "smtp_refused")),
        ("rcpt_450", ("failed", "smtp_450")),
        ("data_451", ("failed", "smtp_451")),
        ("rcpt_550", ("blocked", "smtp_recipient_refused")),
        ("data_554", ("blocked", "smtp_refused")),
        ("drop", ("unknown", "smtp_outcome_unknown")),
        ("timeout", ("unknown", "smtp_outcome_unknown")),
    ],
)
def test_the_mail_adapter_says_what_the_mail_server_did(settings, monkeypatch, fail, outcome):
    """Only a refusal is retried later or dropped; a line lost once DATA went out may have delivered, so it is unknown
    and never sent again by itself (JOB-05). The test drives the real adapter and Django's SMTP backend."""
    import smtplib
    from django.core.mail.utils import DNS_NAME
    from apps.notifications import channels

    server = Mailhost(fail)
    monkeypatch.setattr(smtplib, "SMTP", server)
    monkeypatch.setattr(DNS_NAME, "_fqdn", "synthetic.test", raising=False)
    settings.EMAIL_BACKEND, settings.EMAIL_HOST = (
        "django.core.mail.backends.smtp.EmailBackend",
        "smtp.example.test",
    )
    result = channels.send(
        "email", "synthetic-recipient@techmerion.gr", "Διαβάστε.", "/b/x/", "synthetic-notice", generation=2
    )
    assert (result.status, result.error_code) == outcome
    if fail is None:
        sent = server.sent[0].decode()
        assert result.provider_id == "synthetic-notice.g2" and "Message-ID: <synthetic-notice.g2@" in sent
        assert "://" not in sent  # a notice email carries no link (NOTICE-01)


class PushAnswer:
    def __init__(self, status, retry_after=None, location=None):
        self.status_code = status
        self.headers = {k: v for k, v in {"Retry-After": retry_after, "Location": location}.items() if v}


@pytest.mark.parametrize(
    "status, retry_after, outcome",
    [
        (201, None, ("sent", "", 0)),
        (410, None, ("blocked", "destination_expired", 0)),
        (404, None, ("blocked", "destination_expired", 0)),
        (429, "120", ("failed", "http_429", 120)),
        (503, "999999", ("failed", "http_503", 6 * 3600)),
        (504, None, ("unknown", "gateway_timeout", 0)),
        (
            502,
            None,
            ("unknown", "bad_gateway", 0),
        ),  # A gateway's answer, after the service may have taken it
        (400, None, ("blocked", "http_400", 0)),
        (None, None, ("unknown", "push_transport_error", 0)),
    ],
)
def test_the_push_adapter_says_what_the_push_service_did(settings, monkeypatch, status, retry_after, outcome):
    """A gone subscription is dropped, a busy service is asked again no sooner than it said (capped at six hours), and
    an answer that never came is unknown, never resent by itself."""
    import httpx
    from apps.notifications import channels, webpush

    settings.WEBPUSH_PRIVATE_KEY = "synthetic-not-a-key"

    def push(**kwargs):
        assert kwargs["ttl"] == 86400 and kwargs["timeout"]
        if status is None:
            raise httpx.ConnectError("synthetic: no answer")
        return PushAnswer(
            status, retry_after, "https://fcm.googleapis.com/fcm/synthetic-message" if status == 201 else None
        )

    monkeypatch.setattr(webpush, "push", push)
    result = channels.send(
        "webpush",
        {"endpoint": "https://fcm.googleapis.com/fcm/send/synthetic", "keys": {}},
        "Διαβάστε.",
        "/b/x/",
        "synthetic-notice",
    )
    assert (result.status, result.error_code, result.retry_after) == outcome
    if status == 201:
        assert result.provider_id == "https://fcm.googleapis.com/fcm/synthetic-message"


# Work done for nothing ----------------------------------------------------------------------


def test_an_unchanged_poll_decrypts_nothing(cast, monkeypatch):
    for number in range(3):
        send(cast, "rep", f"SYNTHETIC {number}")
    client = cast.client("rep")
    state = client.get(cast.page(cast.A, "api/messages/"), headers=JSON).json()["state"]
    from apps.messaging import services

    opened, real = [], services.decrypt_text
    monkeypatch.setattr(services, "decrypt_text", lambda *args: opened.append(args[1]) or real(*args))
    again = client.get(cast.page(cast.A, "api/messages/"), {"state": state}, headers=JSON).json()
    given(again.get("unchanged"), "nothing changed between the two polls")
    assert opened == []


def test_an_unchanged_poll_reads_no_message_words_and_a_changed_one_reads_them_in_one_query(cast):
    """The poll of an open conversation selected every message's sealed words every few
    seconds, to compare ids and marks. It reads them only when something changed, all in one query."""
    for number in range(5):
        send(cast, "rep", f"SYNTHETIC {number}")
    client = cast.client("rep")

    def poll(state=None):
        with CaptureQueriesContext(connection) as queries:
            answer = client.get(
                cast.page(cast.A, "api/messages/"), {"state": state} if state else {}, headers=JSON
            )
        words = [q["sql"] for q in queries.captured_queries if '"body_enc"' in q["sql"]]
        return answer.json(), words

    first, words = poll()
    assert len(first["messages"]) == 5 and all("SYNTHETIC" in m["html"] for m in first["messages"])
    assert len(words) == 1  # once for the page of rows, not once for each
    again, words = poll(first["state"])
    assert again.get("unchanged") and words == []
    send(cast, "rep", "SYNTHETIC one more")
    changed, words = poll(first["state"])
    assert len(changed["messages"]) == 6 and "SYNTHETIC one more" in changed["messages"][-1]["html"]
    assert len(words) == 1


def test_a_poll_does_not_walk_the_history_its_reader_may_not_see(cast, monkeypatch):
    send(cast, "helper", "SYNTHETIC mine")
    for number in range(30):
        send(cast, "owner_a", f"SYNTHETIC hidden {number}")
    from apps.messaging import services

    checked, real = [], services.is_visible
    monkeypatch.setattr(
        services,
        "is_visible",
        lambda member, user, message: checked.append(message.id) or real(member, user, message),
    )
    response = cast.client("helper").get(cast.page(cast.A, "api/messages/"), headers=JSON)
    given(len(response.json()["messages"]) == 1, "the helper sees their own message only")
    assert len(checked) <= 5


def test_the_conversation_has_a_chronological_index_per_business(cast):
    with connection.cursor() as cursor:
        cursor.execute("SELECT indexdef FROM pg_indexes WHERE tablename = 'messaging_message'")
        definitions = [row[0] for row in cursor.fetchall()]
    assert any("(business_id, created_at" in definition for definition in definitions), definitions


def test_more_approvals_about_one_file_cost_no_more_access_checks(cast):
    version = report(cast.A)

    def ask():
        assert (
            post(
                cast,
                "admin",
                "approvals/create/",
                {
                    "approver": cast.owner_a.pk,
                    "kind": "internal",
                    "title": "SYNTHETIC",
                    "description": "SYNTHETIC",
                    "document_id": str(version.document_id),
                },
            ).status_code
            == 201
        )

    def cost():
        with CaptureQueriesContext(connection) as queries:
            assert page(cast, "owner_a", "business/").status_code == 200
        return len(queries)

    ask()
    one = cost()
    for _ in range(4):
        ask()
    assert cost() - one <= 2


def test_a_draft_loads_only_the_reports_its_budget_takes(cast, monkeypatch):
    """A draft loaded the thirty newest reports whole, each text up to a million characters, to use about four."""
    from apps.ai_jobs import services

    monkeypatch.setattr(services, "DRAFT_SOURCE_BUDGET", 1)  # the newest report spends it
    for _ in range(3):
        report(cast.A)
    with CaptureQueriesContext(connection) as queries:
        send(cast, "rep", "SYNTHETIC question")
    assert len([q for q in queries if '"documents_document"."text_enc"' in q["sql"]]) == 1


def test_checking_a_drafts_sources_asks_only_what_can_matter(cast):
    report(cast.A)
    send(cast, "rep", "SYNTHETIC question")
    with tenant_context(cast.A.id):
        job = AIJob.objects.get(kind="draft_reply")
        given(any(":" not in key for key in job.source_snapshot), "the draft reads a report file")
        with CaptureQueriesContext(connection) as queries:
            given(source_current(job), "the sources are current")
    assert not [query["sql"] for query in queries if '"publishing_version"."document_id"' in query["sql"]]


def test_a_delivery_job_whose_worker_died_is_freed_and_no_other(db):
    """A delivery job held by a worker whose heartbeat stopped is
    marked failed, so its lock frees the business's notices; one of a live worker, or of another queue, is kept."""
    from django.db import connection
    from core.queue import release_stalled_jobs

    with connection.cursor() as cursor:

        def worker(age):
            cursor.execute(
                "INSERT INTO procrastinate_workers (last_heartbeat) VALUES (now() - %s * interval '1 second') "
                "RETURNING id",
                [age],
            )
            return cursor.fetchone()[0]

        def job(queue, holder):
            cursor.execute(
                "INSERT INTO procrastinate_jobs (queue_name, task_name, lock, args, status, worker_id) "
                "VALUES (%s, 'synthetic', %s, '{}', 'doing', %s) RETURNING id",
                [queue, f"synthetic:{queue}:{holder}", holder],
            )
            return cursor.fetchone()[0]

        dead, alive = worker(300), worker(1)
        stalled, live, other = job("delivery", dead), job("delivery", alive), job("files", dead)
        assert release_stalled_jobs() == [stalled]
        cursor.execute(
            "SELECT id, status FROM procrastinate_jobs WHERE id IN (%s, %s, %s)", [stalled, live, other]
        )
        assert dict(cursor.fetchall()) == {stalled: "failed", live: "doing", other: "doing"}


def killed_mid_scan(business, document_id):
    """The files worker killed (out of memory, a reboot, taskkill) while it scans this file: its job stays 'doing',
    with the file's lock, held by a worker whose heartbeat stopped five minutes ago."""
    with connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO procrastinate_workers (last_heartbeat) VALUES (now() - interval '5 minutes') "
            "RETURNING id"
        )
        worker = cursor.fetchone()[0]
        cursor.execute(
            "INSERT INTO procrastinate_jobs (queue_name, task_name, lock, args, status, worker_id) "
            "VALUES ('files', 'documents.scan_document', %s, %s, 'doing', %s) RETURNING id",
            [
                f"scan:{document_id}",
                json.dumps({"business_id": str(business.id), "document_id": str(document_id)}),
                worker,
            ],
        )
        return cursor.fetchone()[0]


def job_status(job_id):
    with connection.cursor() as cursor:
        cursor.execute("SELECT status FROM procrastinate_jobs WHERE id = %s", [job_id])
        return cursor.fetchone()[0]


def swept(cast):
    errors = io.StringIO()
    call_command("sweep", business=[str(cast.A.id)], stdout=io.StringIO(), stderr=errors)
    given(not errors.getvalue(), errors.getvalue())


def test_a_scan_killed_with_its_worker_is_offered_again_and_a_file_that_kills_it_three_times_stays_closed(
    cast, jobs, scanner
):
    """A scan killed with its worker kept the job 'doing' and the file's lock, so the file stayed
    quarantined for good. The sweep frees it and offers the scan again; the third death on one file is the last: it is
    never scanned again, stays closed to everyone, and the office is told to ask for it again."""
    from apps.businesses.models import OfficeAlert
    from apps.documents.models import Document
    from apps.documents.services import SCAN_DEATHS
    from apps.documents.tasks import scan_document

    doc = stored(cast.A, scan_state="quarantined")
    elsewhere = killed_mid_scan(
        cast.B, stored(cast.B, scan_state="quarantined").id
    )  # another client's sweep frees it
    for death in range(1, SCAN_DEATHS + 1):
        with tenant_context(cast.A.id):
            Document.objects.filter(id=doc.id).update(updated_at=timezone.now() - timedelta(minutes=6))
        jobs.waiting.clear()
        held = killed_mid_scan(cast.A, doc.id)
        swept(cast)
        assert job_status(held) == "failed"
        offered = [
            kw["document_id"] for task, _lock, kw in jobs.waiting if jobs.short(task) == "scan_document"
        ]
        assert offered == ([str(doc.id)] if death < SCAN_DEATHS else []), death
    assert job_status(elsewhere) == "doing"
    # A scan queued before the last death, or offered by a retry, scans nothing.
    jobs.waiting.append(
        (scan_document, f"scan:{doc.id}", {"business_id": str(cast.A.id), "document_id": str(doc.id)})
    )
    jobs.run()
    assert scanner.scanned == []
    with tenant_context(cast.A.id):
        lock_audit_chain()
        scan_for_alerts(timezone.now() + timedelta(hours=1))
        stopped = Document.objects.get(id=doc.id)
        kinds = set(
            OfficeAlert.objects.filter(subject_id=doc.id, resolved_at__isnull=True).values_list(
                "kind", flat=True
            )
        )
    assert (stopped.scan_state, stopped.scan_detail) == ("quarantined", "scan_stopped")
    assert kinds == {"scan_stopped"}  # not «Ο έλεγχος ιών δεν ολοκληρώθηκε», whose retry would change nothing
    assert (
        cast.client("admin").get(cast.page(cast.A, f"documents/{doc.id}/download/"), headers=JSON).status_code
        == 423
    )
    assert (
        "Αρχείο κλειστό: ο έλεγχος ιών σταμάτησε"
        in cast.client("admin").get(cast.page(cast.A, "office/alerts/")).content.decode()
    )


def test_a_scan_that_stalled_past_the_last_count_does_not_reopen_the_file(cast, jobs, monkeypatch):
    """A third attempt that passed its first check, stalled while the sweep counted its death and closed the
    file for good, then came back, wrote its result over «closed for good»."""
    from apps.documents import tasks
    from apps.documents.models import Document
    from apps.documents.services import SCAN_STOPPED

    doc = stored(cast.A, scan_state="quarantined")

    def stalled(raw):
        with tenant_context(cast.A.id):  # the sweep, meanwhile
            Document.objects.filter(id=doc.id).update(scan_detail=SCAN_STOPPED)
        return "clean", "clamav_clean"

    monkeypatch.setattr(tasks, "scan_bytes", stalled)
    tasks.scan_document(str(cast.A.id), str(doc.id))
    with tenant_context(cast.A.id):
        after = Document.objects.get(id=doc.id)
    assert (after.scan_state, after.scan_detail) == ("quarantined", SCAN_STOPPED)


def test_a_report_whose_file_kills_the_scan_three_times_stops_with_the_reason(
    cast, jobs, scanner, monkeypatch
):
    """An office publication stayed «received» for good. It stops as an exception that says why."""
    from apps.businesses.models import OfficeAlert
    from apps.documents.services import SCAN_DEATHS

    office = Office(cast, jobs, monkeypatch)
    submission_id = office.send(b"AFM 094000001 period 2026-09 synthetic report")
    document_id = office.submission(submission_id).document_id
    for _ in range(SCAN_DEATHS):
        killed_mid_scan(cast.A, document_id)
        swept(cast)
    jobs.run("scan_document")  # the scan queued at the upload
    stopped = office.submission(submission_id)
    assert (stopped.status, stopped.script_checks["errors"]) == ("exception", ["scan_stopped"])
    assert scanner.scanned == []
    with tenant_context(cast.A.id):
        lock_audit_chain()
        scan_for_alerts()
        assert (
            OfficeAlert.objects.get(kind="publication_exception", subject_id=submission_id).detail
            == "scan_stopped"
        )
        assert not OfficeAlert.objects.filter(
            subject_id=document_id
        ).exists()  # the publication's alert says it


def test_a_scan_that_ends_while_the_business_is_frozen_opens_nothing_until_it_thaws(cast, jobs):
    """The scanner never looked at the freeze, and a file it had begun opened, with its work queued."""
    from tests.support.acts import flags
    from tests.rules.test_file import upload, GOOD, scan_state

    document_id = upload(cast, "invoice-2026-09.txt", GOOD.encode()).json()["id"]
    flags(cast, read_only=True)
    jobs.run()
    assert scan_state(cast, document_id)[0] == "quarantined"
    flags(cast, read_only=False)
    from apps.documents.tasks import scan_document

    scan_document(business_id=str(cast.A.id), document_id=document_id)  # as the sweep queues it once thawed
    assert scan_state(cast, document_id)[0] == "clean"


def test_an_office_recording_is_said_to_wait_not_to_be_sent(cast):
    """«Στάλθηκε στον πελάτη» for a recording the client cannot see until it is checked and confirmed."""
    from django.core.files.uploadedfile import SimpleUploadedFile

    voice = SimpleUploadedFile(
        "SYNTHETIC-note.wav", b"RIFF\x24\x00\x00\x00WAVEfmt " + bytes(28), content_type="audio/wav"
    )
    held = cast.client("admin").post(cast.page(cast.A, "messages/send/"), {"file": voice}, headers=JSON)
    assert held.status_code == 201, held.content
    assert held.json()["message"].startswith("Αποθηκεύτηκε.") and held.json()["released"] is False
    sent = post(cast, "admin", "messages/send/", {"body": "SYNTHETIC answer"})
    assert sent.json()["message"] == "Στάλθηκε στον πελάτη." and sent.json()["released"] is True


@pytest.mark.parametrize(
    "address",
    [
        "owner@example.test",
        "OWNER@EXAMPLE.TEST",
        "owner@sub.example.test",
        "owner@example.test.",
        "Synthetic <owner@example.test>",
        "owner@example.com",
        "owner@sub.example.org",
        "owner@example.net",
        "owner@invalid",
        "owner@localhost",
        "owner@sample.example",
    ],
)
def test_reserved_recipients_never_open_smtp(settings, monkeypatch, address):
    from apps.notifications import channels

    settings.EMAIL_BACKEND = "django.core.mail.backends.smtp.EmailBackend"

    def forbidden(**kwargs):
        pytest.fail("reserved recipient reached the mail backend")

    monkeypatch.setattr(channels, "get_connection", forbidden)
    result = channels.send_mail(address, "synthetic", "synthetic", "reserved-test")
    assert (result.status, result.error_code) == ("blocked", "reserved_email_destination")


def test_reserved_recipient_still_works_in_local_mail_capture(settings, mailoutbox):
    from apps.notifications import channels

    settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
    result = channels.send_mail("owner@example.test", "synthetic", "synthetic", "local-test")
    assert result.error_code == "email_not_configured"
    assert mailoutbox[-1].to == ["owner@example.test"]


@pytest.mark.parametrize(
    "address",
    ["synthetic-recipient@techmerion.gr", "example.test@techmerion.gr", "owner@example.test.techmerion.gr"],
)
def test_reserved_email_guard_matches_domain_boundaries_only(address):
    from apps.notifications.channels import reserved_email_destination

    assert not reserved_email_destination(address)


def test_a_reserved_address_is_not_an_email_channel_under_real_mail(cast, settings):
    """A test copy mails for real and its synthetic people live at reserved addresses. Each email notice to one could
    only be refused, and every refusal became an office alert waiting for a decision nobody can make: a new one every
    morning. Under real mail no email notice is made for such an address; the in-app one always is."""
    from apps.accounts.models import Person
    from apps.notifications.channels import reserved_email_destination

    assert reserved_email_destination(cast.owner_a.email)
    settings.EMAIL_BACKEND = "django.core.mail.backends.smtp.EmailBackend"
    with tenant_context(cast.A.id):
        made = notify(
            cast.owner_a, "synthetic:reserved", "Διαβάστε.", f"/b/{cast.A.id}/", channels=["inapp", "email"]
        )
        assert [n.channel for n in made] == ["inapp"]
        # A business that chose email alone: this person is told in the app, not left with nothing.
        alone = notify(
            cast.owner_a, "synthetic:reserved-2", "Διαβάστε.", f"/b/{cast.A.id}/", channels=["email"]
        )
        assert [n.channel for n in alone] == ["inapp"]
        # A real address keeps its email notice.
        Person.objects.filter(pk=cast.owner_a.pk).update(email="owner.a@techmerion.gr")
        cast.owner_a.refresh_from_db()
        made = notify(
            cast.owner_a, "synthetic:real", "Διαβάστε.", f"/b/{cast.A.id}/", channels=["inapp", "email"]
        )
        assert [n.channel for n in made] == ["inapp", "email"]


@pytest.mark.parametrize(
    "address, reserved",
    [
        ("person@foo.test", True),
        ("person@foo.ｔｅｓｔ", True),  # fullwidth letters: the wire carries foo.test
        ("person@EXAMPLE.com.", True),
        ("person@printer.local", True),
        ("person@nas.home.arpa", True),
        ("person@build.internal", True),
        ("person@techmerion.gr", False),
        ("person@contest.gr", False),
        ("person@test.gr", False),
        ("person@localexample.org", False),
    ],
)
def test_a_reserved_name_is_known_in_any_spelling(address, reserved):
    from apps.notifications.channels import reserved_email_destination

    assert reserved_email_destination(address) is reserved


def test_reserved_queued_email_is_recorded_once_and_never_retried(cast, settings, monkeypatch):
    from apps.notifications import channels
    from apps.notifications.services import deliver_one

    item = emailed(
        cast
    )  # queued while mail stayed local: under real mail no email notice is made for it (below)
    settings.EMAIL_BACKEND = "django.core.mail.backends.smtp.EmailBackend"
    monkeypatch.setattr(channels, "get_connection", lambda **kwargs: pytest.fail("SMTP opened"))
    due_again(item)
    assert deliver_one(cast.A.id)
    assert current(item).status == "undelivered"
    due_again(item)
    assert not deliver_one(cast.A.id)
    with tenant_context(cast.A.id):
        attempt = NotificationAttempt.objects.get(notification=item)
        assert (attempt.number, attempt.status, attempt.error_code, attempt.provider_id) == (
            1,
            "blocked",
            "reserved_email_destination",
            "",
        )


# An AI piece that is off queues nothing ---------------------------------------------------


CHECK_ONLY = frozenset({"publication_check"})


def test_with_draft_answers_off_a_clients_message_queues_no_draft_job_and_nothing_is_read_for_one(
    cast, settings, monkeypatch
):
    """A draft job holds a sealed copy of the message, of the approved answers and of report text. With the
    piece off the message arrives as ever and the office has its task and its notice; nothing is read for a draft
    and nothing is queued. Switched on, the next message has its draft job as before."""
    import apps.ai_jobs.services as ai

    real, read = ai.decrypt_text, []
    monkeypatch.setattr(ai, "decrypt_text", lambda *args: read.append(args[1]) or real(*args))
    settings.AI_KINDS = CHECK_ONLY
    message = send(cast, "rep", "SYNTHETIC question")
    with tenant_context(cast.A.id):
        assert not AIJob.objects.exists() and read == []
        assert Task.objects.filter(message_id=message).exists()
        assert Notification.objects.filter(event_key=f"message:{message}").exists()
    settings.AI_KINDS = frozenset(ai.KINDS)
    again = send(cast, "rep", "SYNTHETIC another question")
    with tenant_context(cast.A.id):
        job = AIJob.objects.get()
        assert (job.kind, job.status, str(job.subject_id)) == ("draft_reply", "queued", again)
        assert "message" in read


def test_the_other_pieces_that_are_off_queue_nothing_and_what_a_person_asks_for_is_refused_in_words(
    cast, settings
):
    """Voice to text and spoken copies, which the app queues by itself, are simply not queued; an update for the
    clients and a report's narration, which a person asks for, are refused in words and keep nothing."""
    from apps.ai_jobs.services import PIECE_OFF, after_document_scan
    from apps.publishing.models import Version
    from apps.updates.models import UpdateItem
    from tests.support.content import wav

    def recording(name):
        voice = stored(cast.A, name, raw=wav(), source="client", uploaded_by=cast.owner_a)
        with tenant_context(cast.A.id):
            Task.objects.create(business_id=cast.A.id, document=voice, title="SYNTHETIC recording")
            after_document_scan(voice)
            return AIJob.objects.filter(kind="transcribe", subject_id=voice.id).count()

    assert recording("SYNTHETIC-voice-on.wav") == 1  # on: its text is asked for
    settings.AI_KINDS = CHECK_ONLY
    assert recording("SYNTHETIC-voice-off.wav") == 0
    flags(cast, voice_replies=True)
    send(cast, "admin", "SYNTHETIC-RELEASED-REPLY", reply_to=send(cast, "owner_a", "SYNTHETIC question"))
    version = report(cast.A)
    update = post(
        cast,
        "admin",
        "office/updates/",
        {"kind": "news", "title": "SYNTHETIC news", "body": "SYNTHETIC body", "kads": "69"},
    )
    media = post(
        cast,
        "admin",
        f"office/versions/{version.id}/media/",
        {"kind": "narrate", "script": "SYNTHETIC: the quarter in one minute."},
    )
    for refused in (update, media):
        assert refused.status_code == 409, refused.content
        assert (refused.json()["error"], refused.json()["message"]) == ("ai_piece_off", PIECE_OFF)
    with tenant_context(cast.A.id):
        assert set(AIJob.objects.values_list("kind", flat=True)) == {"transcribe"}  # the one from before
        assert not UpdateItem.objects.exists()
        assert Version.objects.get(id=version.id).script_enc == version.script_enc


def test_a_worker_is_handed_only_what_runs_and_what_an_off_piece_had_queued_is_closed_without_its_copy(
    cast, settings
):
    """A job queued while its piece was on is handed to no worker once the piece is off, whatever the worker asks
    for, and the next sweep closes it and empties its sealed copy of the message. The check before publication is
    handed out as ever."""
    send(cast, "rep", "SYNTHETIC question")
    with tenant_context(cast.A.id):
        job = AIJob.objects.get(kind="draft_reply")
        assert job.status == "queued" and bytes(job.input_enc)
    settings.AI_KINDS = CHECK_ONLY
    asked = worker(
        cast.worker_token, cast, "internal/jobs/claim/", {"kinds": ["draft_reply", "publication_check"]}
    )
    assert asked.status_code == 200 and asked.json() == {"job": None}
    with tenant_context(cast.A.id):
        assert AIJob.objects.get(id=job.id).status == "queued"
    call_command("sweep", business=[str(cast.A.id)], stdout=io.StringIO(), stderr=io.StringIO())
    with tenant_context(cast.A.id):
        closed = AIJob.objects.get(id=job.id)
        assert (closed.status, closed.error_code, bytes(closed.input_enc)) == ("stale", "piece_off", b"")


def test_an_installation_in_production_runs_no_ai_unless_its_settings_name_a_piece(settings):
    """No `AI_KINDS` line in production is no AI at all, so a forgotten line switches nothing on; a piece named there
    brings the check before publication with it. Elsewhere an absent line is every piece, as the tests and the
    journeys run. A name that is no piece stops the start."""
    import apps.ai_jobs.services as ai
    from core.validation import ai_pieces

    every = settings.AI_PIECES
    assert set(every) == ai.KINDS == settings.AI_KINDS  # this run is not production
    assert ai_pieces(None, True, every) == ai_pieces("", True, every) == set()
    assert ai_pieces("none", True, every) == ai_pieces("none", False, every) == set()
    assert ai_pieces(None, False, every) == set(every)
    assert ai_pieces(" draft_reply , transcribe ", True, every) == {
        "publication_check",
        "draft_reply",
        "transcribe",
    }
    assert ai_pieces("draft_reply", False, every) == {"publication_check", "draft_reply"}
    with pytest.raises(ValueError):
        ai_pieces("drafts", True, every)


def test_terminal_publication_check_failure_alerts_office_immediately_and_retry_resets_clock(
    cast, jobs, monkeypatch
):
    """When a publication_check job exhausts its 3 attempts, the office
    is alerted immediately (dgx_failed), the UI shows 'Ο έλεγχος AI σταμάτησε' instead of 'Ελέγχεται', digest
    'checking' drops to 0, and clicking retry resets Submission.updated_at so the next sweep does not immediately
    re-alert dgx_pending."""
    from datetime import timedelta
    from django.utils import timezone
    from apps.businesses.models import OfficeAlert
    from apps.businesses.services import act_on_alert, scan_for_alerts
    from apps.publishing.models import Submission
    from core.digest import counts
    from tests.support.acts import page
    from tests.support.content import Office

    office = Office(cast, jobs, monkeypatch)
    raw = f"AFM {cast.A.afm} period 2026-10 SYNTHETIC report".encode()
    sub_id = office.send(raw, name="report.txt", period="2026-10", source_ref="synthetic-dgx-fail")
    office.scan()
    assert office.submission(sub_id).status == "awaiting_ai"

    # Simulate the submission sitting old (>2h) before final failure to also prove retry resets updated_at.
    with tenant_context(cast.A.id):
        Submission.objects.filter(id=sub_id).update(updated_at=timezone.now() - timedelta(hours=3))

    # Three failed worker attempts -> terminal failure raises dgx_failed immediately.
    for attempt in range(1, 4):
        if attempt == 1:
            claimed = worker(
                cast.worker_token, cast, "internal/jobs/claim/", {"kinds": ["publication_check"]}
            ).json()["job"]
        else:
            with tenant_context(cast.A.id):
                AIJob.objects.filter(id=claimed["id"]).update(
                    lease_until=timezone.now() - timedelta(seconds=1)
                )
            claimed = worker(
                cast.worker_token, cast, "internal/jobs/claim/", {"kinds": ["publication_check"]}
            ).json()["job"]
        assert claimed is not None
        resp = worker(
            cast.worker_token,
            cast,
            f"internal/jobs/{claimed['id']}/fail/",
            {"lease": claimed["lease"], "error": "provider_error"},
        )
        assert resp.status_code == 200
        assert resp.json()["status"] == ("failed" if attempt == 3 else "retrying")

    with tenant_context(cast.A.id):
        from core.policy import RIGHTS

        alert = OfficeAlert.objects.get(
            kind="publication_stalled", subject_id=sub_id, resolved_at__isnull=True
        )
        assert alert.detail == "dgx_failed"
        rights = frozenset(RIGHTS)
        assert counts([rights])[rights]["checking"] == 0

    publish_html = page(cast, "admin", "office/publish/").content.decode()
    assert "Ο έλεγχος AI σταμάτησε" in publish_html
    detail_html = page(cast, "admin", f"office/publish/{sub_id}/").content.decode()
    assert "Ο έλεγχος AI απέτυχε έπειτα από τρεις προσπάθειες" in detail_html

    # Office retries via the alert -> alert closes, fresh job queued, updated_at refreshed so sweep does not re-alert.
    with tenant_context(cast.A.id):
        lock_audit_chain()
        act_on_alert(cast.admin, alert.id, "retry", "")
        assert scan_for_alerts() == []
        assert not OfficeAlert.objects.filter(
            kind="publication_stalled", subject_id=sub_id, resolved_at__isnull=True
        ).exists()
        assert AIJob.objects.filter(kind="publication_check", subject_id=sub_id, status="queued").exists()
    assert "Ο έλεγχος AI σταμάτησε" not in page(cast, "admin", "office/publish/").content.decode()


def test_idle_worker_claim_respects_a_frozen_or_paused_business(cast):
    path = "internal/jobs/claim/"
    flags(cast, read_only=True)
    frozen = worker(cast.worker_token, cast, path, {"kinds": ["publication_check"]})
    assert frozen.status_code == 423 and frozen.json()["error"] == "read_only"

    flags(cast, read_only=False, ai_paused=True)
    for kind in ("publication_check", "no_such_kind"):
        paused = worker(cast.worker_token, cast, path, {"kinds": [kind]})
        assert paused.status_code == 200 and paused.json() == {"job": None}


def test_empty_worker_claim_takes_no_business_lock_and_still_reclaims_expired_leases(cast):
    """Bucket 2 (worker): an idle worker_claim poll uses a lock-free pre-check (zero FOR UPDATE / FOR NO KEY UPDATE
    locks and <= 9 statements, down from 13 statements + 3 locks), while still locking to claim queued jobs or
    reclaim expired leases."""
    from datetime import timedelta
    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    from django.utils import timezone
    from apps.ai_jobs.models import AIJob
    from apps.ai_jobs.services import enqueue

    # Even an empty first poll records contact. Measure the next poll inside the five-minute throttle.
    assert cast.worker.last_seen_at is None
    cold = worker(cast.worker_token, cast, "internal/jobs/claim/", {"kinds": ["publication_check"]})
    assert cold.status_code == 200 and cold.json() == {"job": None}
    cast.worker.refresh_from_db()
    assert cast.worker.last_seen_at is not None
    with CaptureQueriesContext(connection) as queries:
        empty = worker(cast.worker_token, cast, "internal/jobs/claim/", {"kinds": ["publication_check"]})
    assert empty.status_code == 200 and empty.json() == {"job": None}
    locks = [q["sql"] for q in queries if "FOR UPDATE" in q["sql"] or "FOR NO KEY UPDATE" in q["sql"]]
    assert locks == [], locks
    assert len(queries) <= 9, [q["sql"] for q in queries]

    # Invalid job kind is still refused cleanly in the lock-free phase.
    bad = worker(cast.worker_token, cast, "internal/jobs/claim/", {"kinds": ["no_such_kind"]})
    assert bad.status_code == 400 and bad.json()["error"] == "invalid_job_kinds"

    # A queued job enters Phase 2, takes the lock, and is leased normally; an expired lease is reclaimed too.
    with tenant_context(cast.A.id):
        job = enqueue("publication_check", "submission", cast.A.id, {"hello": "world"})
    claimed = worker(
        cast.worker_token, cast, "internal/jobs/claim/", {"kinds": ["publication_check"]}
    ).json()["job"]
    assert claimed and claimed["id"] == str(job.id)
    with tenant_context(cast.A.id):
        AIJob.objects.filter(id=job.id).update(lease_until=timezone.now() - timedelta(seconds=5))
    reclaimed = worker(
        cast.worker_token, cast, "internal/jobs/claim/", {"kinds": ["publication_check"]}
    ).json()["job"]
    assert reclaimed and reclaimed["id"] == str(job.id) and reclaimed["lease"] != claimed["lease"]
