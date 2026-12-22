"""GDPR data-subject requests: access/portability export (`export_person_data`, art. 15/20) and audited rectification
(`update_person`, art. 16). Synthetic cast only."""

import io
import json
import zipfile
from datetime import timedelta
import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone
from apps.accounts.models import Invitation, Person
from apps.accounts.services import TERMS_VERSION
from apps.audit.models import AuditEvent
from apps.audit.services import lock_audit_chain, record, verify_chain
from apps.obligations.models import RequestLine
from core.tenancy import tenant_context
from tests.support.acts import post, send
from tests.support.content import stored, wav


def test_export_person_data_includes_terms_invitations_transcripts_request_answers_and_safe_audit(
    cast, tmp_path
):
    """Access export covers terms acceptance, activation IP/browser, audio transcripts,
    document-request answers and sanitized audit details while excluding other people's files and private messages."""
    now = timezone.now()
    Person.objects.filter(pk=cast.rep.pk).update(terms_version=TERMS_VERSION, terms_accepted_at=now)
    with tenant_context(cast.A.id):
        inv = Invitation.objects.create(
            business_id=cast.A.id,
            person=cast.rep,
            token_hash="a" * 64,
            role="representative",
            rights=["messages", "documents", "tasks"],
            expires_at=now + timedelta(days=3),
            used_at=now,
            used_ip="198.51.100.42",
            used_agent="SyntheticBrowser/1.0",
            email_status="sent",
        )
        lock_audit_chain()
        record(
            "synthetic.check",
            str(cast.rep.pk),
            cast.rep,
            {
                "channel": "web",
                "ip_hash": "secret-hmac-hash",
                "office_key_id": "secret-key-id",
                "token_digest": "secret-digest",
            },
        )
    send(cast, "rep", "SYNTHETIC rep message")
    send(cast, "owner_a", "SYNTHETIC other persons private message")
    voice = stored(
        cast.A,
        "voice-note.wav",
        wav(),
        source="client",
        uploaded_by=cast.rep,
        text="SYNTHETIC Greek transcript",
    )
    purged_doc = stored(
        cast.A, "old-invoice.pdf", b"%PDF-1.7 SYNTHETIC", source="client", uploaded_by=cast.rep
    )
    with tenant_context(cast.A.id):
        from apps.documents.models import Document

        Document.objects.filter(id=purged_doc.id).update(purged_at=now)
    other_file = stored(
        cast.A, "owners-secret.txt", b"SYNTHETIC owner only", source="client", uploaded_by=cast.owner_a
    )
    created = post(
        cast,
        "admin",
        "office/requests/",
        {"lines": "SYNTHETIC bank extract", "period": "2026-10", "note": "SYNTHETIC note"},
    )
    assert created.status_code == 201
    line_id = created.json()["lines"][0]
    with tenant_context(cast.A.id):
        rev = RequestLine.objects.get(id=line_id).revision
    answered = post(
        cast,
        "rep",
        f"requests/{line_id}/missing/",
        {"note": "SYNTHETIC no activity this month", "revision": rev},
    )
    assert answered.status_code == 200

    out_path = tmp_path / "dsar.zip"
    stdout = io.StringIO()
    call_command(
        "export_person_data", business=str(cast.A.id), email=cast.rep.email, out=str(out_path), stdout=stdout
    )
    summary = json.loads(stdout.getvalue())
    assert summary["files"] == 1 and summary["messages"] >= 1

    # Existing output path is refused.
    with pytest.raises(CommandError, match="already exists"):
        call_command(
            "export_person_data",
            business=str(cast.A.id),
            email=cast.rep.email,
            out=str(out_path),
            stdout=io.StringIO(),
        )

    with zipfile.ZipFile(out_path, "r") as zf:
        names = set(zf.namelist())
        assert "data.json" in names
        assert f"files/{voice.id}_voice-note.wav" in names
        assert not any(str(other_file.id) in name for name in names)
        assert not any(str(purged_doc.id) in name for name in names)
        payload = json.loads(zf.read("data.json").decode("utf-8"))

    assert payload["person"]["terms_version"] == TERMS_VERSION
    assert payload["person"]["terms_accepted_at"] is not None
    matched_invs = [i for i in payload["invitations"] if i["used_ip"] == "198.51.100.42"]
    assert len(matched_invs) == 1
    assert matched_invs[0]["used_agent"] == "SyntheticBrowser/1.0"
    assert inv.token_hash not in json.dumps(payload)
    assert payload["files"][0]["transcript"] == "SYNTHETIC Greek transcript"
    assert payload["removed_files"] == [
        {
            "name": "old-invoice.pdf",
            "uploaded": payload["removed_files"][0]["uploaded"],
            "period": "",
            "removed_from_server": payload["removed_files"][0]["removed_from_server"],
        }
    ]
    assert len(payload["document_request_answers"]) == 1
    assert payload["document_request_answers"][0]["answer"] == "SYNTHETIC no activity this month"
    synthetic_audit = [e for e in payload["audit_events"] if e["event"] == "synthetic.check"]
    assert len(synthetic_audit) == 1
    assert synthetic_audit[0]["metadata"]["channel"] == "web"
    assert set(synthetic_audit[0]["metadata"]) <= {"channel", "at"}
    assert "secret-hmac-hash" not in json.dumps(payload)
    assert "secret-key-id" not in json.dumps(payload)
    assert "secret-digest" not in json.dumps(payload)
    assert "SYNTHETIC other persons private message" not in json.dumps(payload)

    with tenant_context(cast.A.id):
        assert AuditEvent.objects.filter(event="person.data_exported", object_id=str(cast.rep.pk)).exists()
        assert verify_chain()["valid"]


def test_update_person_rectifies_details_with_audit_trail_and_guards(cast, monkeypatch):
    """GDPR art. 16: audited correction updates name/email without leaking PII into audit metadata and refuses
    misuse."""
    import core.directory

    original_email = cast.rep.email
    dry_out = io.StringIO()
    call_command(
        "update_person",
        email=original_email,
        new_email="rep.corrected@example.test",
        first_name="Νίκος",
        last_name="Διορθωμένος",
        reason="DSAR-16-2026-001",
        business=[str(cast.A.id)],
        dry_run=True,
        stdout=dry_out,
    )
    dry = json.loads(dry_out.getvalue())
    assert dry == {
        "dry_run": True,
        "person_id": cast.rep.pk,
        "changed_fields": ["email", "first_name", "last_name"],
        "businesses": [str(cast.A.id)],
    }
    cast.rep.refresh_from_db()
    assert cast.rep.email == original_email  # dry-run writes nothing

    # Refuses business where person does not belong, email collision, blank reason, no-op, and office assistant.
    with pytest.raises(CommandError, match="no membership or invitation"):
        call_command(
            "update_person",
            email=original_email,
            first_name="Άλλο",
            reason="DSAR-16-2026-001",
            business=[str(cast.B.id)],
        )
    with pytest.raises(CommandError, match="already uses that email"):
        call_command(
            "update_person",
            email=original_email,
            new_email=cast.owner_a.email,
            reason="DSAR-16-2026-001",
            business=[str(cast.A.id)],
        )
    with pytest.raises(CommandError, match="reason"):
        call_command(
            "update_person",
            email=original_email,
            first_name="Άλλο",
            reason="   ",
            business=[str(cast.A.id)],
        )
    with pytest.raises(CommandError, match="No changes requested"):
        call_command(
            "update_person",
            email=original_email,
            new_email=original_email,
            reason="DSAR-16-2026-001",
            business=[str(cast.A.id)],
        )
    assistant = Person.objects.create(
        username="assistant-test", email="assistant.test@example.test", agent=True
    )
    with pytest.raises(CommandError, match="assistant"):
        call_command(
            "update_person",
            email=assistant.email,
            first_name="Renamed",
            reason="DSAR-16-2026-001",
            business=[str(cast.A.id)],
        )

    # Apply correction using --all-businesses discovery.
    monkeypatch.setattr(core.directory, "all_business_ids", lambda: [str(cast.A.id), str(cast.B.id)])
    apply_out = io.StringIO()
    call_command(
        "update_person",
        email=original_email,
        new_email="Rep.Corrected@Example.Test",
        first_name="Νίκος",
        last_name="Διορθωμένος",
        reason="DSAR-16-2026-001",
        all_businesses=True,
        stdout=apply_out,
    )
    applied = json.loads(apply_out.getvalue())
    assert applied == {
        "dry_run": False,
        "person_id": cast.rep.pk,
        "changed_fields": ["email", "first_name", "last_name"],
        "businesses": [str(cast.A.id)],
    }
    cast.rep.refresh_from_db()
    assert (cast.rep.email, cast.rep.first_name, cast.rep.last_name) == (
        "rep.corrected@example.test",
        "Νίκος",
        "Διορθωμένος",
    )
    with tenant_context(cast.A.id):
        event = AuditEvent.objects.get(event="person.corrected", object_id=str(cast.rep.pk))
        assert event.metadata["fields"] == ["email", "first_name", "last_name"]
        assert event.metadata["reason"] == "DSAR-16-2026-001"
        assert "rep.corrected" not in json.dumps(event.metadata)
        assert "Διορθωμένος" not in json.dumps(event.metadata)
        assert verify_chain()["valid"]
    with tenant_context(cast.B.id):
        assert not AuditEvent.objects.filter(event="person.corrected").exists()


def test_update_person_rolls_back_atomically_if_second_business_audit_fails(cast, monkeypatch):
    """A failure writing the second business's audit event must roll back both the Person edit and the
    first business's audit event so no partial state commits and a retry succeeds cleanly."""
    from apps.audit import services as audit_services

    original_first = cast.admin.first_name
    real_record = audit_services.record
    seen = []

    def fail_on_second(event, object_id, actor=None, metadata=None, actor_kind="person"):
        if event == "person.corrected":
            seen.append(object_id)
            if len(seen) == 2:
                raise RuntimeError("SYNTHETIC second business audit failure")
        return real_record(event, object_id, actor, metadata, actor_kind)

    monkeypatch.setattr(audit_services, "record", fail_on_second)
    with pytest.raises(RuntimeError, match="SYNTHETIC second business audit failure"):
        call_command(
            "update_person",
            email=cast.admin.email,
            first_name="ΑτομικήΔιόρθωση",
            reason="DSAR-16-2026-ATOMIC",
            business=[str(cast.A.id), str(cast.B.id)],
        )

    cast.admin.refresh_from_db()
    assert cast.admin.first_name == original_first
    for business in (cast.A, cast.B):
        with tenant_context(business.id):
            assert not AuditEvent.objects.filter(event="person.corrected").exists()

    # Retrying after the transient failure succeeds cleanly across both businesses.
    monkeypatch.setattr(audit_services, "record", real_record)
    out = io.StringIO()
    call_command(
        "update_person",
        email=cast.admin.email,
        first_name="ΑτομικήΔιόρθωση",
        reason="DSAR-16-2026-ATOMIC",
        business=[str(cast.A.id), str(cast.B.id)],
        stdout=out,
    )
    cast.admin.refresh_from_db()
    assert cast.admin.first_name == "ΑτομικήΔιόρθωση"
    for business in (cast.A, cast.B):
        with tenant_context(business.id):
            assert (
                AuditEvent.objects.filter(event="person.corrected", object_id=str(cast.admin.pk)).count() == 1
            )
            assert verify_chain()["valid"]
