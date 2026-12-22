"""Publication receipts must not keep financial content after the report's purge."""

from datetime import timedelta
import json
import pytest
from io import StringIO

from django.core.management import call_command
from django.utils import timezone

from apps.audit.services import lock_audit_chain
from apps.audit.models import AuditEvent
from apps.documents.services import expire_folder
from apps.publishing.models import Submission, Version
from apps.publishing.services import publish, withdraw, scrub_purged_checks
from core.runtime import decrypt_text, encrypt_text
from core.tenancy import tenant_context
from tests.support.content import Office, report


def test_purging_a_reviewed_report_removes_amounts_from_both_receipt_copies(cast, jobs, monkeypatch):
    office = Office(cast, jobs, monkeypatch, auto=True)
    raw = f"AFM {cast.A.afm} period 2026-09 SYNTHETIC sales 41.300,00 EUR".encode()
    item = office.through(raw, summary="SYNTHETIC sales 48.210,40 EUR")
    assert item.status == "ready"
    assert item.script_checks["unsupported_amounts"] == ["48.210,40"]
    with tenant_context(cast.A.id):
        lock_audit_chain()
        version = publish(item.id, cast.admin, note="SYNTHETIC reviewed discrepancy", rendered_review=True)
        version = Version.objects.get(id=version.id)
        assert version.checks["scripted"]["unsupported_amounts"] == ["48.210,40"]
        assert expire_folder(now=timezone.now() + timedelta(days=31)) == 1
        item = Submission.objects.get(id=item.id)
        version = Version.objects.get(id=version.id)
        receipts = json.dumps([item.script_checks, version.checks])
        assert "48.210,40" not in receipts
        assert "unsupported_amounts" not in receipts
        assert item.script_checks["sha256"] == item.expected_sha256
        assert version.checks["scripted"]["sha256"] == item.expected_sha256


def test_the_cleanup_is_scoped_dry_by_default_and_preserves_active_receipts(cast, jobs, monkeypatch):
    office = Office(cast, jobs, monkeypatch, auto=True)
    raw = f"AFM {cast.A.afm} period 2026-09 SYNTHETIC sales 41.300,00 EUR".encode()
    old = office.through(raw, summary="SYNTHETIC sales 48.210,40 EUR")
    with tenant_context(cast.A.id):
        lock_audit_chain()
        version = publish(old.id, cast.admin, note="SYNTHETIC review", rendered_review=True)
        assert expire_folder(now=timezone.now() + timedelta(days=31)) == 1
        # An already-purged receipt written by the previous version of the app.
        legacy = {
            "ok": False,
            "errors": ["unsupported_amounts"],
            "sha256": old.expected_sha256,
            "unsupported_amounts": ["48.210,40"],
        }
        Submission.objects.filter(id=old.id).update(script_checks=legacy)
        Version.objects.filter(id=version.id).update(checks={"scripted": legacy, "ai": {"ok": False}})
    active = office.through(raw + b" active", summary="SYNTHETIC sales 48.210,40 EUR")

    def command(business, apply=False):
        output = StringIO()
        call_command(
            "scrub_purged_checks",
            "--business",
            str(business.id),
            *(["--apply"] if apply else []),
            stdout=output,
        )
        return output.getvalue().strip()

    assert command(cast.B, apply=True) == "Cleaned 0 purged publication receipts"
    assert command(cast.A) == "Would clean 2 purged publication receipts"
    with tenant_context(cast.A.id):
        assert Submission.objects.get(id=old.id).script_checks == legacy
        assert Version.objects.get(id=version.id).checks["scripted"] == legacy
    assert command(cast.A, apply=True) == "Cleaned 2 purged publication receipts"
    assert command(cast.A, apply=True) == "Cleaned 0 purged publication receipts"
    with tenant_context(cast.A.id):
        kept = Submission.objects.get(id=old.id).script_checks
        assert kept == {k: v for k, v in legacy.items() if k != "unsupported_amounts"}
        assert Version.objects.get(id=version.id).checks == {"scripted": kept, "ai": {"ok": False}}
        assert Submission.objects.get(id=active.id).script_checks["unsupported_amounts"] == ["48.210,40"]


@pytest.mark.parametrize("withdraw_before_purge", [True, False])
def test_withdrawal_retains_the_event_but_no_free_text_after_purge(cast, withdraw_before_purge):
    version = report(cast.A)
    reason = "SYNTHETIC private withdrawal reason"
    with tenant_context(cast.A.id):
        lock_audit_chain()
        if withdraw_before_purge:
            version = withdraw(version.id, cast.admin, reason)
            assert (
                decrypt_text(version.withdrawal_note_enc, "version-withdrawal-note", cast.A.id, version.id)
                == reason
            )
        assert expire_folder(now=timezone.now() + timedelta(days=31)) == 1
        if not withdraw_before_purge:
            withdraw(version.id, cast.admin, reason)
        version = Version.objects.get(id=version.id)
        assert not version.withdrawal_note_enc
        assert version.status == "withdrawn" and version.withdrawn_at
        event = AuditEvent.objects.get(event="publication.withdrawn", object_id=str(version.id))
        assert event.actor_id == cast.admin.pk and event.metadata["version"] == version.number
        assert event.metadata["at"] and reason not in json.dumps(event.metadata)


def test_cleanup_removes_a_legacy_note_even_when_checks_are_already_clean(cast):
    old, active = report(cast.A), report(cast.A)
    with tenant_context(cast.A.id):
        lock_audit_chain()
        # Purge only the old file, then model a pre-fix receipt. The active note must survive.
        from apps.relay.services import purge

        purge("file", old.document, "folder_expired", timezone.now())
        old_note = encrypt_text("SYNTHETIC old reason", "version-withdrawal-note", cast.A.id, old.id)
        Version.objects.filter(id=old.id).update(withdrawal_note_enc=old_note)
        withdraw(active.id, cast.admin, "SYNTHETIC active reason")
        assert scrub_purged_checks() == 1
        assert Version.objects.get(id=old.id).withdrawal_note_enc
        assert scrub_purged_checks(apply=True) == 1
        assert scrub_purged_checks(apply=True) == 0
        assert not Version.objects.get(id=old.id).withdrawal_note_enc
        assert Version.objects.get(id=active.id).withdrawal_note_enc
