import json
from pathlib import Path
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connection


class Command(BaseCommand):
    help = "Verify non-owner PostgreSQL runtime role, forced RLS and audit privileges. Does not certify security."

    def add_arguments(self, parser):
        parser.add_argument(
            "--require-scanner",
            action="store_true",
            help="Also require a live ClamAV answer (always on in production).",
        )
        parser.add_argument(
            "--no-scanner",
            action="store_true",
            help="For the courier: it never touches files, so a scanner restart must not stop notices.",
        )

    def handle(self, *args, **options):
        expected = json.loads((Path(__file__).resolve().parents[4] / "docs/SCOPED_TABLES.json").read_text())
        with connection.cursor() as c:
            c.execute(
                "SELECT current_user,rolsuper,rolbypassrls,rolcreatedb,rolcreaterole FROM pg_roles WHERE rolname=current_user"
            )
            role, superuser, bypass, createdb, createrole = c.fetchone()
            if any([superuser, bypass, createdb, createrole]):
                raise CommandError("Runtime role has excessive privileges")
            c.execute(
                "SELECT c.relname,c.relrowsecurity,c.relforcerowsecurity,r.rolname FROM pg_class c JOIN pg_roles r ON r.oid=c.relowner WHERE c.relnamespace='public'::regnamespace"
            )
            tables = {r[0]: r[1:] for r in c.fetchall()}
            for table in expected:
                row = tables.get(table)
                if not row or not row[0] or not row[1] or row[2] == role:
                    raise CommandError("Missing forced RLS or runtime owns " + table)
            c.execute(
                "SELECT has_table_privilege(current_user,'audit_auditevent','UPDATE'),has_table_privilege(current_user,'audit_auditevent','DELETE'),has_table_privilege(current_user,'audit_auditevent','TRUNCATE')"
            )
            if any(c.fetchone()):
                raise CommandError("Audit table is not append-only for runtime role")
            transport = ""
            host = str(settings.DATABASES["default"]["HOST"] or "")
            from core.validation import LOCAL_DB_HOSTS

            if settings.MODE == "production" and not (host.startswith("/") or host in LOCAL_DB_HOSTS):
                # The live session itself must be TLS (settings already refused a weaker configuration).
                c.execute("SELECT ssl FROM pg_stat_ssl WHERE pid=pg_backend_pid()")
                row = c.fetchone()
                if not row or not row[0]:
                    raise CommandError("Database session is not encrypted")
                transport = "; database session is TLS (verify-full)"
        scanner = ""
        if (settings.MODE == "production" or options["require_scanner"]) and not options["no_scanner"]:
            # Uploads wait in quarantine while the scanner is down; refuse to start rather than queue silently.
            from apps.documents import clamav

            try:
                answer = clamav.Scanner(
                    host=settings.CLAMAV_HOST, port=settings.CLAMAV_PORT, timeout=10
                ).ping()
            except Exception as e:
                raise CommandError("ClamAV not reachable at the configured CLAMAV_HOST") from e
            if answer != "PONG":
                raise CommandError("ClamAV did not answer PONG")
            scanner = "; ClamAV answered"
        self.stdout.write(
            "PASS: runtime role is non-owner/NOBYPASSRLS; forced RLS checked on "
            + str(len(expected))
            + " tables; audit is append-only"
            + transport
            + scanner
        )
