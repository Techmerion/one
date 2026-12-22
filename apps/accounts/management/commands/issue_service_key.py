import os
import json
import secrets
from pathlib import Path
from datetime import timedelta
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone
from core.crypto import token_digest
from core.tenancy import tenant_context
from apps.accounts.models import ServiceCredential
from apps.businesses.models import Business


class Command(BaseCommand):
    help = "Create one revocable, business-scoped service credential; writes it to a mode-0600 file."

    def add_arguments(self, p):
        p.add_argument("--business", action="append", required=True)
        p.add_argument("--scope", action="append", required=True)
        p.add_argument("--out", required=True)
        p.add_argument("--label", required=True)
        p.add_argument(
            "--follow-firm",
            default="",
            help="worker:claim only: also serve businesses this firm creates later",
        )

    def handle(self, *args, **o):
        from uuid import UUID

        bids = [str(UUID(x)) for x in o["business"]]
        if not set(o["scope"]) <= {
            "publish:write",
            "publish:auto",
            "worker:claim",
            "numbers:write",
            "obligations:write",
            "relay:archive",
        }:
            raise CommandError("Unknown scope")
        # The office archive's key reads every item of its clients (tools/office_archive.py): it carries nothing else.
        if "relay:archive" in o["scope"] and set(o["scope"]) != {"relay:archive"}:
            raise CommandError("relay:archive is issued alone")
        follow = str(UUID(o["follow_firm"])) if o["follow_firm"] else None
        if follow and sorted(set(o["scope"])) != ["worker:claim"]:
            raise CommandError("Only a worker:claim credential may follow a firm")
        # The clients it serves, for the office's folders and its own systems (tools/client_folders.py, api/figures/,
        # api/obligations/): each read in its own tenant context, never from a list of every client. An unknown one
        # stops before a credential exists.
        clients = []
        for bid in bids:
            with tenant_context(bid):
                found = Business.objects.filter(id=bid).values("afm", "name").first()
            if not found:
                raise CommandError("Unknown business")
            clients.append({"id": bid, "afm": found["afm"], "name": found["name"]})
        target = Path(o["out"])
        token = secrets.token_urlsafe(48)
        fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            row = ServiceCredential.objects.create(
                name=o["label"],
                token_hash=token_digest(settings.TOKEN_PEPPER, token, "service"),
                business_ids=bids,
                scopes=sorted(set(o["scope"])),
                expires_at=timezone.now() + timedelta(days=30),
                follows_firm=follow,
            )
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "id": str(row.id),
                        "token": token,
                        "business_ids": bids,
                        "expires_at": row.expires_at.isoformat(),
                        "scopes": row.scopes,
                        "hub": settings.PUBLIC_ORIGIN,
                        "businesses": clients,
                    },
                    f,
                    ensure_ascii=False,
                )
        except Exception:
            target.unlink(missing_ok=True)
            raise
        self.stdout.write("Created scoped credential file. Transfer into a vault and remove the local file.")
