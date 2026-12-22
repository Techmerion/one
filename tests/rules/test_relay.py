"""RELAY: messages, office notes and the clients' own files stay on the server
30 days, like the office's files, and leave only once the office archive holds them. Nothing is pushed to devices and
nobody is reminded to collect anything. The purge runs only with RELAY_PURGE on (it waits for the office archive); a
file that server work or a pending approval still needs is never purged."""

from datetime import timedelta
from django.utils import timezone
from tests.support.acts import post, send
from tests.support.content import report, stored, wav
from tests.support.defects import given
from core.tenancy import tenant_context
from apps.ai_jobs.models import AIJob
from apps.audit.services import lock_audit_chain
from apps.businesses.models import OfficeAlert
from apps.documents.models import Document
from apps.messaging.models import Message
from apps.notifications.models import Notification
from apps.relay.services import DEADLINE, acknowledge, envelope, sweep, waiting


def client_items(cast):
    """A client's file, a client's recording and a client's message, each offered now; the message has its AI draft
    job queued, as a question does."""
    sent = stored(cast.A, "SYNTHETIC-invoice.txt", source="client", uploaded_by=cast.owner_a)
    voice = stored(cast.A, "voice-note.wav", wav(), source="client", uploaded_by=cast.owner_a)
    question = send(cast, "owner_a", "SYNTHETIC question")
    with tenant_context(cast.A.id):
        return [("file", sent.id), ("file", voice.id), ("message", Message.objects.get(id=question).id)]


def rows(cast, items):
    from apps.relay.services import _model

    with tenant_context(cast.A.id):
        return {item_id: _model(kind).objects.get(id=item_id) for kind, item_id in items}


def archive(cast, items):
    """The office archive stores each item's current envelope, as slice D1 will."""
    with tenant_context(cast.A.id):
        lock_audit_chain()
        for kind, item_id in items:
            row = rows(cast, [(kind, item_id)])[item_id]
            acknowledge(kind, item_id, envelope(kind, row)[1])


def swept(cast, days):
    with tenant_context(cast.A.id):
        lock_audit_chain()
        sweep(now=timezone.now() + timedelta(days=days))


def purged(cast, items):
    return {item_id: row.purged_at is not None for item_id, row in rows(cast, items).items()}


def test_everything_stays_thirty_days_and_leaves_once_the_archive_holds_it(cast, settings):
    settings.RELAY_PURGE = True
    assert DEADLINE == timedelta(days=30)
    items = client_items(cast)
    with tenant_context(cast.A.id):
        listed = {entry["id"] for entry in waiting()[0]}
        notices = Notification.objects.count()
    assert {str(item_id) for _kind, item_id in items} <= listed  # the archive is offered every item
    archive(cast, items)
    with tenant_context(cast.A.id):
        assert not {entry["id"] for entry in waiting()[0]} & {str(item_id) for _kind, item_id in items}
    swept(cast, 29)
    assert not any(purged(cast, items).values())  # held by the archive, but not yet 30 days
    swept(cast, 31)
    assert all(purged(cast, items).values())
    with tenant_context(cast.A.id):
        assert Notification.objects.count() == notices  # nobody is reminded to collect anything
        assert (
            AIJob.objects.get(subject_id=items[2][1]).status == "stale"
        )  # the 30 days ended the draft's work
    assert (
        cast.client("owner_a").get(cast.page(cast.A, f"documents/{items[0][1]}/download/")).status_code == 410
    )


def test_what_the_archive_lacks_stays_past_its_thirty_days_and_the_office_is_told(cast, settings):
    settings.RELAY_PURGE = True
    items = client_items(cast)
    archive(cast, items[1:])
    swept(cast, 31)
    assert purged(cast, items) == {items[0][1]: False, items[1][1]: True, items[2][1]: True}
    with tenant_context(cast.A.id):
        assert OfficeAlert.objects.filter(kind="archive_behind", resolved_at__isnull=True).count() == 1
    archive(cast, items[:1])
    swept(cast, 32)
    assert all(purged(cast, items).values())
    with tenant_context(cast.A.id):
        assert not OfficeAlert.objects.filter(kind="archive_behind", resolved_at__isnull=True).exists()


def test_with_the_switch_off_none_of_these_leaves(cast, settings):
    settings.RELAY_PURGE = False
    items = client_items(cast)
    archive(cast, items)
    swept(cast, 90)
    assert not any(purged(cast, items).values())


def test_malware_rejected_by_antivirus_is_purged_even_when_relay_purge_is_off(cast, settings):
    """AV-rejected malware is never kept on the server, even while RELAY_PURGE waits for the office archive."""
    from apps.audit.models import AuditEvent

    settings.RELAY_PURGE = False
    clean_items = client_items(cast)
    malware = stored(cast.A, "SYNTHETIC-bad.txt", raw=b"SYNTHETIC malware bytes", source="client")
    with tenant_context(cast.A.id):
        Document.objects.filter(id=malware.id).update(scan_state="rejected", scan_detail="malware_found")
    swept(cast, 0)
    with tenant_context(cast.A.id):
        refreshed = Document.objects.get(id=malware.id)
        assert refreshed.purged_at is not None and bytes(refreshed.text_enc) == b""
        assert AuditEvent.objects.filter(event="relay.purged", object_id=str(malware.id)).exists()
        assert not AuditEvent.objects.filter(event="relay.started").exists()
    assert not any(purged(cast, clean_items).values())


def test_devices_have_no_sync_of_their_own(cast):
    """Nothing downloads by itself: the device store's endpoints are gone."""
    for path in ("sync/", f"sync/file/{cast.A.id}/bytes/"):
        assert cast.client("owner_a").get(cast.page(cast.A, path)).status_code == 404


def narration(cast):
    """A report's narration as the worker leaves it: a clean, unpublished file whose job waits in office review."""
    version = report(cast.A)
    media = stored(cast.A, "narration.wav", wav(), source="worker", published=False, right="reports")
    with tenant_context(cast.A.id):
        job = AIJob.objects.create(
            kind="narrate",
            subject_kind="version",
            subject_id=version.id,
            status="review",
            output_document=media,
        )
    return media, job


def test_the_file_of_a_pending_approval_is_never_purged_as_abandoned_media(cast, settings):
    settings.RELAY_PURGE = True
    media, job = narration(cast)
    asked = post(
        cast,
        "admin",
        "approvals/create/",
        {
            "approver": cast.owner_a.pk,
            "kind": "internal",
            "title": "SYNTHETIC",
            "description": "SYNTHETIC",
            "document_id": str(media.id),
        },
    )
    if asked.status_code != 201:  # refusing media still in review is the other way to keep the rule
        assert asked.status_code == 409
        return
    with tenant_context(cast.A.id):
        AIJob.objects.filter(id=job.id).update(status="stale", error_code="relay_deadline")
        lock_audit_chain()
        sweep()
        given(
            Document.objects.filter(source="worker").count() == 1, "the narration is the only generated file"
        )
        assert Document.objects.get(id=media.id).purged_at is None


def test_finished_ai_work_keeps_no_client_text(cast):
    """A job settled over an hour ago keeps no input and a draft out of review keeps
    no text; a running job, one settled just now and a draft still in review keep theirs."""
    from datetime import timedelta
    from django.utils import timezone
    from apps.messaging.models import DraftReply
    from apps.relay.services import clean_finished_work

    question = send(cast, "owner_a", "SYNTHETIC question")
    with tenant_context(cast.A.id):

        def job(status, age):
            made = AIJob.objects.create(
                kind="draft_reply",
                subject_kind="message",
                subject_id=question,
                status=status,
                input_enc=b"SYNTHETIC input",
            )
            AIJob.objects.filter(id=made.id).update(updated_at=timezone.now() - age)
            return made.id

        settled, fresh = job("applied", timedelta(hours=2)), job("failed", timedelta(minutes=5))
        running = job("leased", timedelta(hours=2))
        sent = DraftReply.objects.create(message_id=question, body_enc=b"SYNTHETIC draft", status="sent")
        waiting = DraftReply.objects.create(message_id=question, body_enc=b"SYNTHETIC draft", status="review")
        lock_audit_chain()
        clean_finished_work()
        kept = {
            item.id: bytes(item.input_enc) for item in AIJob.objects.filter(id__in=[settled, fresh, running])
        }
        drafts = {
            item.id: bytes(item.body_enc) for item in DraftReply.objects.filter(id__in=[sent.id, waiting.id])
        }
    assert kept == {settled: b"", fresh: b"SYNTHETIC input", running: b"SYNTHETIC input"}
    assert drafts == {sent.id: b"", waiting.id: b"SYNTHETIC draft"}


def test_sweep_report_is_strictly_read_only_and_matches_actual_sweep_removals(cast, settings, monkeypatch):
    """`sweep --report` writes nothing (no relay.started, no audit/alert/row change, zero content
    in output), refuses --loop, and predicts the exact items removed by expire_folder + relay.sweep."""
    import io
    import json
    from datetime import timedelta
    import pytest
    from django.core.management import call_command
    from django.core.management.base import CommandError
    from django.utils import timezone
    from apps.approvals.models import Approval
    from apps.audit.models import AuditEvent
    from apps.businesses.models import BusinessSettings, OfficeAlert
    from apps.documents.services import expire_folder
    from apps.messaging.models import Message
    from apps.relay.models import Delivery
    from apps.relay.services import acknowledge, envelope, started

    secret_text = "SYNTHETIC-CONFIDENTIAL-BODY-TEXT-999"
    secret_name = "SYNTHETIC-SECRET-FILENAME-999.txt"
    now = timezone.now()
    old = now - timedelta(days=35)

    # Create a mix of items past 30 days (and a malware file + abandoned worker output).
    malware = stored(cast.A, "bad-" + secret_name, b"SYNTHETIC bad", source="client", scan_state="rejected")
    folder_go = report(cast.A, name="go-" + secret_name).document
    folder_held = report(cast.A, name="held-" + secret_name).document
    client_file_go = stored(
        cast.A, "cgo-" + secret_name, b"SYNTHETIC client", source="client", published=False
    )
    client_file_held = stored(
        cast.A, "cheld-" + secret_name, b"SYNTHETIC client held", source="client", published=False
    )
    abandoned_worker = stored(
        cast.A, "abandoned.wav", wav(), source="worker", published=False, right="reports"
    )
    msg_archived_id = send(cast, "owner_a", secret_text + " archived")
    msg_missing_id = send(cast, "owner_a", secret_text + " missing")

    with tenant_context(cast.A.id):
        for doc in (folder_go, folder_held, client_file_go, client_file_held, abandoned_worker):
            Document.objects.filter(id=doc.id).update(created_at=old, scanned_at=old, relay_from=old)
        Message.objects.filter(id__in=[msg_archived_id, msg_missing_id]).update(
            created_at=old, released_at=old
        )
        Approval.objects.create(
            requested_by=cast.admin,
            approver=cast.owner_a,
            kind="internal",
            title="SYNTHETIC hold folder",
            document=folder_held,
            decision="pending",
        )
        Approval.objects.create(
            requested_by=cast.admin,
            approver=cast.owner_a,
            kind="internal",
            title="SYNTHETIC hold client",
            document=client_file_held,
            decision="pending",
        )
        # Archive msg_archived, client_file_go, client_file_held (leave msg_missing unarchived).
        lock_audit_chain()
        for kind, row in (
            ("message", Message.objects.get(id=msg_archived_id)),
            ("file", Document.objects.get(id=client_file_go.id)),
            ("file", Document.objects.get(id=client_file_held.id)),
        ):
            _raw, digest = envelope(kind, row)
            acknowledge(kind, row.id, digest)

    def snapshot():
        with tenant_context(cast.A.id):
            last = AuditEvent.objects.order_by("-sequence").first()
            return (
                AuditEvent.objects.count(),
                last.sequence if last else 0,
                last.entry_hash if last else "",
                OfficeAlert.objects.count(),
                Document.objects.count(),
                Document.objects.filter(purged_at__isnull=False).count(),
                Message.objects.count(),
                Message.objects.filter(purged_at__isnull=False).count(),
                Delivery.objects.count(),
                BusinessSettings.objects.count(),
            )

    with pytest.raises(CommandError):
        call_command("sweep", "--report", "--loop")

    # 1. With RELAY_PURGE=False: strictly zero DB writes, zero content leaked, relay items kept for relay_purge_off.
    settings.RELAY_PURGE = False
    before = snapshot()
    out = io.StringIO()
    call_command("sweep", "--report", "--business", str(cast.A.id), stdout=out)
    assert snapshot() == before
    raw_off = out.getvalue()
    assert secret_text not in raw_off and secret_name not in raw_off
    rep_off = json.loads(raw_off)["businesses"][0]
    assert rep_off["relay_purge"] is False and rep_off["relay_started_at"] is None
    will_off = {(x["kind"], x["id"], x["rule"]) for x in rep_off["will_remove"]}
    assert ("file", str(malware.id), "rejected_malware") in will_off
    assert ("file", str(folder_go.id), "folder_expired") in will_off
    assert not any(x["rule"] == "relay_thirty_days" for x in rep_off["will_remove"])
    kept_off = {(x["kind"], x["id"]): set(x["reasons"]) for x in rep_off["kept_past_30_days"]}
    assert kept_off[("file", str(folder_held.id))] == {"pending_approval"}
    assert "relay_purge_off" in kept_off[("message", str(msg_archived_id))]
    assert {"relay_purge_off", "archive_missing"}.issubset(kept_off[("message", str(msg_missing_id))])

    # 2. With RELAY_PURGE=True BEFORE relay.started exists: report must NOT create relay.started!
    settings.RELAY_PURGE = True
    before_on = snapshot()
    out_grace = io.StringIO()
    call_command("sweep", "--report", "--business", str(cast.A.id), stdout=out_grace)
    assert snapshot() == before_on
    rep_grace = json.loads(out_grace.getvalue())["businesses"][0]
    assert rep_grace["relay_started_at"] is None
    kept_grace = {(x["kind"], x["id"]): set(x["reasons"]) for x in rep_grace["kept_past_30_days"]}
    assert "relay_clock_not_started" in kept_grace[("message", str(msg_archived_id))]

    # 3. With RELAY_PURGE=True AND relay.started > 30 days ago (simulated by advancing clock 35 days, since
    # audit_auditevent is append-only in PostgreSQL): report matches EXACT items purged by real sweep!
    with tenant_context(cast.A.id):
        lock_audit_chain()
        started()
    future = now + timedelta(days=35)
    monkeypatch.setattr(timezone, "now", lambda: future)
    before_final = snapshot()
    out_on = io.StringIO()
    call_command("sweep", "--report", "--business", str(cast.A.id), stdout=out_on)
    assert snapshot() == before_final
    rep_on = json.loads(out_on.getvalue())["businesses"][0]
    predicted_purge = {
        (x["kind"], x["id"]) for x in rep_on["will_remove"] if x["kind"] in ("file", "message", "note")
    }
    expected_purge = {
        ("file", str(malware.id)),
        ("file", str(folder_go.id)),
        ("file", str(client_file_go.id)),
        ("file", str(abandoned_worker.id)),
        ("message", str(msg_archived_id)),
    }
    assert predicted_purge == expected_purge
    kept_on = {(x["kind"], x["id"]): set(x["reasons"]) for x in rep_on["kept_past_30_days"]}
    assert kept_on[("file", str(folder_held.id))] == {"pending_approval"}
    assert kept_on[("file", str(client_file_held.id))] == {"pending_approval"}
    assert kept_on[("message", str(msg_missing_id))] == {"archive_missing"}

    # Execute actual expire_folder() + relay.sweep() and verify the exact same set was purged.
    with tenant_context(cast.A.id):
        lock_audit_chain()
        expire_folder(now=future)
        sweep(now=future)
        purged_files = {
            ("file", str(i))
            for i in Document.objects.filter(purged_at__isnull=False).values_list("id", flat=True)
        }
        purged_msgs = {
            ("message", str(i))
            for i in Message.objects.filter(purged_at__isnull=False).values_list("id", flat=True)
        }
    assert (purged_files | purged_msgs) == predicted_purge


def test_a_backlog_leaves_in_short_turns_with_the_outcome_of_one_pass(cast, settings, monkeypatch):
    """The sweep's retention work takes the business lock for one batch of each list at a time (relay.services.Turn):
    one pass held it for every row past its 30 days, and a client's own write waits 15 seconds at most. The batches
    together do what the one pass did: what the archive holds leaves, what it lacks stays, and the office is told
    by the last batch, also when the item it lacks was in the first."""
    from apps.relay import services
    from apps.relay.services import Turn

    settings.RELAY_PURGE = True
    monkeypatch.setattr(services, "RETENTION_BATCH", 1)
    items = client_items(cast)
    archive(cast, items[1:])  # the oldest file is the one the archive lacks
    turn = Turn(now=timezone.now() + timedelta(days=31))
    told = []
    while not told or turn.more:
        turn.more = False
        with tenant_context(cast.A.id):
            lock_audit_chain()
            sweep(turn=turn)
            told.append(OfficeAlert.objects.filter(kind="archive_behind", resolved_at__isnull=True).count())
    assert len(told) > 1 and told[:-1] == [0] * (len(told) - 1) and told[-1] == 1
    assert purged(cast, items) == {items[0][1]: False, items[1][1]: True, items[2][1]: True}


def test_the_terms_and_the_privacy_page_name_everything_a_trace_keeps():
    """Both pages said that a trace "without content" stays (who, when, kind, period, size, hash),
    while the row also keeps the file's name, and a report keeps its title, its ΑΦΜ, its source reference and its
    retry key; the list «Έληξαν» shows the name or the title. A field added to what a submission keeps fails here
    until the pages have words for it."""
    from pathlib import Path
    from apps.publishing.services import NAMING

    words = {
        "title": "τίτλος της αναφοράς",
        "afm": "ΑΦΜ της επιχείρησης",
        "source_ref": "κωδικοί",
        "idempotency_key": "κωδικοί",
        "period": "περίοδο",
        "sha256": "αποτύπωμα",
        "category": "είδος",
        "kind": "είδος",
    }
    assert set(NAMING) == set(words)
    root = Path(__file__).resolve().parents[2]
    for name in ("terms.html", "privacy.html"):
        page = (root / "templates" / name).read_text(encoding="utf-8")
        trace = next(line for line in page.splitlines() if "ίχν" in line and "αποτύπωμα" in line)
        for field, word in words.items():
            assert word in trace, (name, field)
        assert "όνομα του αρχείου" in trace, name  # Document.name stays with the row (relay.purge)
        assert "χωρίς περιεχόμενο" not in trace, name


def test_the_privacy_page_says_how_long_backups_stay_by_what_the_server_is_set_to(client, settings):
    """The page said that a backup stays
    "until the period the office sets ends" while no period was set and the Drive copy only grows. It now says the
    three numbers the server is set to, or that none is set and every backup stays, and that the Drive copy is never
    pruned with the server's."""
    import pytest
    from core.validation import backup_keep

    assert backup_keep("", None, " ") is None
    assert backup_keep("30", " 12 ", "6") == {"daily": 30, "weekly": 12, "monthly": 6}
    for wrong in (
        ("30", "", ""),
        ("30", "12", "0"),
        ("30", "12", "six"),
        ("30", "12", "-6"),
        ("30", "12", "6.5"),
    ):
        with pytest.raises(ValueError):
            backup_keep(*wrong)
    settings.BACKUP_KEEP = None
    page = client.get("/privacy/").content.decode()
    assert "δεν έχει οριστεί ακόμη πόσο κρατιούνται" in page and "τα παλαιότερα σβήνονται" not in page
    settings.BACKUP_KEEP = backup_keep("30", "12", "6")
    page = client.get("/privacy/").content.decode()
    assert "για 30 ημέρες" in page and "για 12 εβδομάδες" in page and "για 6 μήνες" in page
    assert "δεν έχει οριστεί ακόμη" not in page
    assert "Δεύτερο αντίγραφο" not in page  # said only of an installation that names where it is kept
    settings.INSTALLATION = {**settings.INSTALLATION, "backup_location": "SYNTHETIC αποθήκη, Ελλάδα"}
    page = client.get("/privacy/").content.decode()
    assert (
        "Δεύτερο αντίγραφο, κρυπτογραφημένο πριν φύγει από τον server" in page and "SYNTHETIC αποθήκη" in page
    )
