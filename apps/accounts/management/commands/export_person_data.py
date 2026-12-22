"""A copy of one person's data in one business, for a data-subject access request (GDPR art. 15).

    python manage.py export_person_data --business <id> --email <address> --out /secure/path/request.zip

Staff-operated on purpose: a person checks who is asking before anything leaves. The ZIP
holds a readable JSON of the person's account, devices, channels, messages, notifications, approvals, decisions and
audit events, plus the files they uploaded that the server still holds (delivered ones are listed by name). Other
people's messages are included only where they were addressed to this person; nobody else's files are. The file is
written 0600 and recorded in the audit trail."""

import io
import json
import os
import zipfile
from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q
from core.runtime import decrypt_text
from core.tenancy import tenant_context


def _when(value):
    return value.isoformat() if value else None


_OMIT_META_KEYS = {"ip_hash", "credential", "service_credential_id", "office_key_id"}


def _safe_audit_metadata(meta):
    """Export safe, non-secret audit context (excluding internal HMAC hashes, tokens and credential ids)."""
    if not isinstance(meta, dict):
        return {}
    clean = {}
    for key, value in meta.items():
        lowered = str(key).lower()
        if lowered in _OMIT_META_KEYS or any(tok in lowered for tok in ("hash", "token", "secret", "digest")):
            continue
        if isinstance(value, (str, int, float, bool)) or value is None:
            clean[key] = value
        elif isinstance(value, list) and all(
            isinstance(v, (str, int, float, bool)) or v is None for v in value
        ):
            clean[key] = value
    return clean


def collect(person):
    """Everything about `person` in the current business. Call inside tenant_context."""
    from apps.accounts.models import ChannelBinding, Device, Invitation
    from apps.approvals.models import Approval
    from apps.audit.models import AuditEvent
    from apps.businesses.models import Membership
    from apps.decisions.models import Decision
    from apps.documents.models import Document
    from apps.messaging.models import Message
    from apps.notifications.models import Notification
    from apps.obligations.models import RequestLine
    from core.tenancy import current_scope

    bid = current_scope().business_id
    member = Membership.objects.filter(person=person).first()
    data = {
        "person": {
            "email": person.email,
            "first_name": person.first_name,
            "last_name": person.last_name,
            "joined": _when(person.date_joined),
            "terms_version": person.terms_version,
            "terms_accepted_at": _when(person.terms_accepted_at),
        },
        "membership": member
        and {
            "role": member.role,
            "rights": member.rights,
            "active": member.active,
            "news_notices": not member.updates_opt_out,
            "since": _when(member.created_at),
        },
        "devices": [
            {
                "label": d.label,
                "type": d.key_type,
                "created": _when(d.created_at),
                "last_used": _when(d.last_used_at),
                "revoked": _when(d.revoked_at),
            }
            for d in Device.objects.filter(person=person).order_by("created_at")
        ],
        "invitations": [
            {
                "role": inv.role,
                "created": _when(inv.created_at),
                "expires": _when(inv.expires_at),
                "used": _when(inv.used_at),
                "revoked": _when(inv.revoked_at),
                "replaces_devices": inv.replaces_devices,
                "used_ip": str(inv.used_ip) if inv.used_ip else None,
                "used_agent": inv.used_agent,
                "email_status": inv.email_status,
            }
            for inv in Invitation.objects.filter(person=person, business_id=bid).order_by("created_at")
        ],
        "channels": [
            {"channel": c.channel, "created": _when(c.created_at), "revoked": _when(c.revoked_at)}
            for c in ChannelBinding.objects.filter(person=person, business_id=bid).order_by("created_at")
        ],
        "messages": [
            {
                "time": _when(m.created_at),
                "direction": m.direction,
                "channel": m.channel,
                "from_this_person": m.sender_id == person.pk,
                "automatic": m.automatic,
                "text": decrypt_text(m.body_enc, "message", m.business_id, m.id),  # "" once removed
                "removed_from_server": _when(m.purged_at),
                "file": m.document.name if m.document_id else None,
            }
            for m in Message.objects.filter(Q(sender=person) | Q(audience_person=person))
            .select_related("document")
            .order_by("created_at")
        ],
        "document_request_answers": [
            {
                "title": line.title,
                "period": line.period,
                "status": line.status,
                "answered": _when(line.answered_at if line.answered_by_id == person.pk else line.missing_at),
                # The words with «Δεν υπάρχει» are whoever said them: not of a person who sent files after.
                "answer": decrypt_text(line.answer_enc, "request-answer", line.business_id, line.id)
                if (line.missing_by_id or line.answered_by_id) == person.pk
                else "",
            }
            for line in RequestLine.objects.filter(Q(answered_by=person) | Q(missing_by=person)).order_by(
                "answered_at", "created_at"
            )
        ],
        "notifications": [
            {"time": _when(n.created_at), "channel": n.channel, "status": n.status, "text": n.action_text}
            for n in Notification.objects.filter(recipient=person).order_by("created_at")
        ],
        "approvals": [
            {
                "title": a.title,
                "decision": a.decision,
                "decided": _when(a.decided_at),
                "comment": decrypt_text(a.comment_enc, "approval-comment", a.business_id, a.id),
            }
            for a in Approval.objects.filter(approver=person).order_by("created_at")
        ],
        "decisions_confirmed": [
            {"title": d.title, "confirmed": _when(d.confirmed_at)}
            for d in Decision.objects.filter(confirmed_by=person).order_by("confirmed_at")
        ],
        "audit_events": [
            {
                "time": _when(e.created_at),
                "event": e.event,
                "actor_kind": e.actor_kind,
                "object_id": e.object_id,
                "metadata": _safe_audit_metadata(e.metadata),
            }
            for e in AuditEvent.objects.filter(actor=person).order_by("sequence")
        ],
    }
    # Files past their 30 days keep only their tombstone here: listed by name, their bytes are not read.
    data["removed_files"] = [
        {
            "name": d.name,
            "uploaded": _when(d.created_at),
            "period": d.period,
            "removed_from_server": _when(d.purged_at),
        }
        for d in Document.objects.filter(
            uploaded_by=person, withdrawn=False, purged_at__isnull=False
        ).order_by("created_at")
    ]
    files = list(
        Document.objects.filter(
            uploaded_by=person, withdrawn=False, scan_state="clean", purged_at__isnull=True
        ).order_by("created_at")
    )
    return data, files


def build_zip(data, files):
    """Outside any transaction: reading every file could outlast the database's idle limit."""
    from apps.documents.storage import read_object
    from core.validation import safe_filename

    data["files"] = []
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for doc in files:
            name = f"files/{doc.id}_{safe_filename(doc.name)}"
            archive.writestr(name, read_object(doc))
            entry = {"file": name, "uploaded": _when(doc.created_at), "period": doc.period}
            if doc.mime.startswith("audio/") and doc.text_enc:
                entry["transcript"] = decrypt_text(doc.text_enc, "document-text", doc.business_id, doc.id)
            data["files"].append(entry)
        archive.writestr("data.json", json.dumps(data, ensure_ascii=False, indent=2))
    return buffer.getvalue()


class Command(BaseCommand):
    help = "Write a ZIP with one person's data in one business (data-subject access request)."

    def add_arguments(self, parser):
        parser.add_argument("--business", required=True)
        parser.add_argument("--email", required=True)
        parser.add_argument("--out", required=True)

    def handle(self, *args, **options):
        from apps.accounts.models import Person
        from apps.audit.services import lock_audit_chain, record

        person = Person.objects.filter(email__iexact=options["email"].strip()).first()
        if not person:
            raise CommandError("No person with that email.")
        if os.path.exists(options["out"]):
            raise CommandError("The output file already exists; choose a new name.")
        with tenant_context(options["business"]):
            data, files = collect(person)
        raw = build_zip(data, files)
        with tenant_context(options["business"]):
            lock_audit_chain()
            record(
                "person.data_exported",
                str(person.pk),
                None,
                {"messages": len(data["messages"]), "files": len(data["files"])},
                "system",
            )
        fd = os.open(options["out"], os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
        self.stdout.write(
            json.dumps(
                {"written": options["out"], "messages": len(data["messages"]), "files": len(data["files"])}
            )
        )
