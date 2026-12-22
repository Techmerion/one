"""An actual LOCAL synthetic restore exercise in CI, NOT proof of a second-EU-provider restore.
Needs a privileged disposable PostgreSQL CI server for role/target creation only.
The runtime app and normal tests remain non-owner/NOBYPASSRLS.
"""

import os
import secrets
import subprocess
import tempfile
import json
import uuid
from pathlib import Path
import psycopg
from psycopg import sql

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")


def main():
    import django

    django.setup()
    from django.conf import settings

    if settings.MODE != "test" or not settings.DB_NAME.startswith("test_"):
        raise ValueError("Disposable test environment required")
    from core.tenancy import tenant_context
    from core.runtime import crypto
    from apps.businesses.models import Business, Firm
    from apps.documents.services import receive_file
    from django.core.files.uploadedfile import SimpleUploadedFile

    firm = Firm.objects.create(name="SYNTHETIC restore test")
    bid = uuid.uuid4()
    with tenant_context(bid):
        Business.objects.create(id=bid, firm=firm, name="SYNTHETIC restore business", afm="000000099")
        document = receive_file(
            SimpleUploadedFile("restore.txt", b"SYNTHETIC RESTORE VERIFICATION"), source="client"
        )
    password = secrets.token_urlsafe(32)
    backup_role = "techmerion_backup_ci"
    admin = {**os.environ, "PGUSER": "postgres", "PGPASSWORD": os.getenv("CI_PG_SUPER_PASSWORD", "")}
    with psycopg.connect(
        host=os.environ["PGHOST"],
        port=os.environ.get("PGPORT", "5432"),
        dbname=os.environ["PGDATABASE"],
        user="postgres",
        password=admin["PGPASSWORD"],
        autocommit=True,
    ) as c:
        c.execute(
            sql.SQL("CREATE ROLE {} LOGIN BYPASSRLS NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD {}").format(
                sql.Identifier(backup_role), sql.Literal(password)
            )
        )
        c.execute(sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(sql.Identifier(backup_role)))
        c.execute(
            sql.SQL("GRANT SELECT ON ALL TABLES IN SCHEMA public TO {}").format(sql.Identifier(backup_role))
        )
        c.execute(
            sql.SQL("GRANT SELECT ON ALL SEQUENCES IN SCHEMA public TO {}").format(
                sql.Identifier(backup_role)
            )
        )
        c.execute("CREATE DATABASE restore_check_techmerion")
    with tempfile.TemporaryDirectory(prefix="techmerion-restore-ci-") as tmp:
        tmp = Path(tmp)
        password_file = tmp / "restic-password"
        password_file.write_text(secrets.token_urlsafe(48))
        password_file.chmod(0o600)
        env = {
            **os.environ,
            "PGUSER": backup_role,
            "PGPASSWORD": password,
            "RESTIC_REPOSITORY": str(tmp / "repository"),
            "RESTIC_PASSWORD_FILE": str(password_file),
            "PRIVATE_STORAGE": "local",
            "CIPHERTEXT_ROOT": str(ROOT / ".runtime/ciphertext"),
            "BACKUP_STAGING_MIN_FREE_GB": "1",
        }
        subprocess.run(["restic", "init"], env=env, check=True)
        subprocess.run(
            ["python", "-m", "tools.backup", "--work", str(tmp / "bundle")], cwd=ROOT, env=env, check=True
        )
        subprocess.run(
            ["restic", "restore", "latest", "--target", str(tmp / "retrieved")], env=env, check=True
        )
        bundles = list((tmp / "retrieved").rglob("database.dump"))
        assert len(bundles) == 1
        bundle = bundles[0].parent
        target = tmp / "restored-objects"
        subprocess.run(
            [
                "python",
                "-m",
                "tools.restore_check",
                "--bundle",
                str(bundle),
                "--database",
                "restore_check_techmerion",
                "--objects",
                str(target),
            ],
            cwd=ROOT,
            env=admin,
            check=True,
        )
        manifest = json.loads((bundle / "manifest.json").read_text())
        item = next(x for x in manifest["documents"] if x["id"] == str(document.id))
        recovered = crypto().open(
            (target / item["storage_key"]).read_bytes(), "document", str(bid), str(document.id)
        )
        assert recovered == b"SYNTHETIC RESTORE VERIFICATION"
        print(
            "ACTUAL LOCAL SYNTHETIC RESTORE: PostgreSQL row counts, ciphertext hashes and AEAD decryption passed. Remote EU provider/PITR not tested by this job."
        )


if __name__ == "__main__":
    main()
