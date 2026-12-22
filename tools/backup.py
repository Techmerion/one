"""Snapshot PostgreSQL plus referenced ciphertext; restic encrypts the bundle at the second location.
Dedicated backup role: SELECT/BYPASSRLS only, never used by the app. Keys are NOT included.
Requires RESTIC_REPOSITORY, RESTIC_PASSWORD_FILE, PG*, and (for S3) S3_* credentials from a vault.
Run in a dedicated backup container/host. --dry-run never says a backup was performed.
Off-site copy: with OFFSITE_REPOSITORY (e.g. sftp:backup-host:/one) and OFFSITE_PASSWORD_FILE, each new snapshot is
copied there with `restic copy` and that repository is checked too; OFFSITE_SFTP_COMMAND pins the SSH key and host.
Retention: optional BACKUP_KEEP_DAILY, BACKUP_KEEP_WEEKLY, BACKUP_KEEP_MONTHLY (positive integers) and/or
BACKUP_KEEP_WITHIN (e.g. 30d) run `restic forget --tag techmerion-daily --group-by tags --prune` plus `restic check`
after a verified backup and off-site copy; set BACKUP_PRUNE_OFFSITE=true to apply the same policy to
OFFSITE_REPOSITORY."""

import argparse
import datetime
import hashlib
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from core.validation import safe_relative, db_transport_error

STAGING_KEEP_HOURS = int(
    os.getenv("BACKUP_STAGING_KEEP_HOURS", "48")
)  # failed runs kept this long, as evidence
STAGING_MIN_FREE = int(os.getenv("BACKUP_STAGING_MIN_FREE_GB", "20")) * 1024**3
# Far longer than any write transaction may run (statements stop at 15 s, an idle transaction at 30 s;
# config/settings).
REPLAY_MARGIN = datetime.timedelta(minutes=10)
HASH_CHUNK = 1024 * 1024
POSITIVE_INT = re.compile(r"^[1-9]\d*$")
WITHIN_DURATION = re.compile(r"^[1-9]\d*[hdwmy]$")


def _hash_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(HASH_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _copy_and_hash(source, target):
    digest = hashlib.sha256()
    with open(source, "rb") as src, open(target, "wb") as dst:
        for chunk in iter(lambda: src.read(HASH_CHUNK), b""):
            digest.update(chunk)
            dst.write(chunk)
    return digest.hexdigest()


def retention_args():
    """Parse and validate optional restic retention settings. Fail closed on any malformed value."""
    args = []
    for unit in ("daily", "weekly", "monthly"):
        env_name = f"BACKUP_KEEP_{unit.upper()}"
        raw = os.getenv(env_name, "").strip()
        if raw:
            if not POSITIVE_INT.fullmatch(raw):
                raise ValueError(f"{env_name} must be a positive integer")
            args += [f"--keep-{unit}", raw]
    within = os.getenv("BACKUP_KEEP_WITHIN", "").strip()
    if within:
        if not WITHIN_DURATION.fullmatch(within):
            raise ValueError("BACKUP_KEEP_WITHIN must be a positive duration like 30d, 12w, 6m or 1y")
        args += ["--keep-within", within]
    prune_offsite = os.getenv("BACKUP_PRUNE_OFFSITE", "").strip().lower()
    if prune_offsite not in ("", "false", "true"):
        raise ValueError("BACKUP_PRUNE_OFFSITE must be true or false")
    return args


def prune_backups(flags=None):
    """Apply configured restic retention policy after backup, check and off-site copy have succeeded."""
    flags = retention_args() if flags is None else flags
    if not flags:
        return False
    # Each backup uses a fresh container hostname and /work/run-<ts> path; group by tag so daily snapshots rotate
    # together.
    forget_cmd = ["forget", "--tag", "techmerion-daily", "--group-by", "tags", *flags, "--prune"]
    subprocess.run(["restic", *forget_cmd], check=True)
    subprocess.run(["restic", "check"], check=True)
    if os.getenv("OFFSITE_REPOSITORY") and os.getenv("BACKUP_PRUNE_OFFSITE", "").strip().lower() == "true":
        offsite_restic(*forget_cmd)
        offsite_restic("check")
    return True


def prune_staging(parent, now=None):
    """A failed run's bundle (an unencrypted database dump) is kept for diagnosis, but only for a bounded
    time; successful runs delete theirs at once. Only run-* directories this tool created are touched."""
    now = now or time.time()
    removed = 0
    for child in Path(parent).glob("run-*"):
        if (
            child.is_dir()
            and not child.is_symlink()
            and now - child.stat().st_mtime > STAGING_KEEP_HOURS * 3600
        ):
            shutil.rmtree(child)
            removed += 1
    return removed


def backup(work):
    import psycopg

    reason = db_transport_error(
        os.getenv("PGHOST", ""), os.getenv("PGSSLMODE", ""), os.getenv("PGSSLROOTCERT", "")
    )
    if reason:
        raise ValueError("Backup database transport: " + reason)
    retention_flags = retention_args()
    work = Path(work)
    prune_staging(work.parent)
    if shutil.disk_usage(work.parent).free < STAGING_MIN_FREE:
        raise ValueError("Backup staging has too little free space")
    work.mkdir(mode=0o700, parents=False, exist_ok=False)
    os.chmod(work, 0o700)
    objects = work / "objects"
    objects.mkdir(mode=0o700)
    if os.getenv("PGUSER") in {"techmerion_app", "techmerion_owner"}:
        raise ValueError("Use the separate read-only backup role")
    with psycopg.connect("") as conn:
        with conn.transaction():
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            conn.execute(
                "SET LOCAL row_security=off"
            )  # Fails, rather than producing an empty backup, without BYPASSRLS.
            # The database's own time, no later than its snapshot: a restore replays what changed after it.
            snapshot_at = conn.execute("SELECT now()").fetchone()[0]
            # A lock that began before the snapshot and committed after it carries an earlier time and is in neither:
            # a restore revokes again from well before. Revoking twice changes nothing.
            replay_from = (snapshot_at - REPLAY_MARGIN).isoformat()
            snapshot_at = snapshot_at.isoformat()
            snapshot = conn.execute("SELECT pg_export_snapshot()").fetchone()[0]
            rows = conn.execute(
                "SELECT id,business_id,storage_key FROM documents_document WHERE purged_at IS NULL"
            ).fetchall()  # a purged file's object is deleted
            subprocess.run(
                [
                    "pg_dump",
                    "--format=custom",
                    "--snapshot=" + snapshot,
                    "--file=" + str(work / "database.dump"),
                ],
                check=True,
            )
            table_counts = {}
            for (table,) in conn.execute("SELECT tablename FROM pg_tables WHERE schemaname='public'"):
                from psycopg import sql

                table_counts[table] = conn.execute(
                    sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(table))
                ).fetchone()[0]
            manifest = []
            if os.getenv("PRIVATE_STORAGE") == "s3":
                import boto3

                storage = boto3.client(
                    "s3",
                    endpoint_url=os.environ["S3_ENDPOINT"],
                    region_name=os.environ["S3_REGION"],
                    aws_access_key_id=os.environ["S3_ACCESS_KEY"],
                    aws_secret_access_key=os.environ["S3_SECRET_KEY"],
                )
            for doc_id, bid, key in rows:
                safe_relative(key)
                target = objects / (str(doc_id) + ".cipher")
                if os.getenv("PRIVATE_STORAGE") == "s3":
                    storage.download_file(os.environ["S3_BUCKET"], key, str(target))
                    ciphertext_sha256 = _hash_file(target)
                else:
                    source = Path(os.environ["CIPHERTEXT_ROOT"]).resolve() / key
                    if Path(os.environ["CIPHERTEXT_ROOT"]).resolve() not in source.resolve().parents:
                        raise ValueError("Storage escape")
                    ciphertext_sha256 = _copy_and_hash(source, target)
                manifest.append(
                    {
                        "id": str(doc_id),
                        "business_id": str(bid),
                        "storage_key": key,
                        "file": target.name,
                        "ciphertext_sha256": ciphertext_sha256,
                    }
                )
    (work / "manifest.json").write_text(
        json.dumps(
            {
                "documents": manifest,
                "table_counts": table_counts,
                "contains_keys": False,
                "database_snapshot_at": snapshot_at,
                "replay_revocations_from": replay_from,
            },
            indent=2,
        )
    )
    subprocess.run(["restic", "backup", "--json", "--tag", "techmerion-daily", str(work)], check=True)
    # Plain `check` reads the index, not the data: a seventh of the packs is read back each day, by weekday, so the
    # whole repository is read every week.
    subprocess.run(["restic", "check", data_subset()], check=True)
    offsite_copy()
    prune_backups(retention_flags)
    # Stored and verified at the second location: the local plaintext bundle is no longer needed.
    shutil.rmtree(work)
    heartbeat(os.getenv("BACKUP_HEARTBEAT_URL", ""))


def data_subset():
    return f"--read-data-subset={datetime.date.today().weekday() + 1}/7"


def offsite_restic(*args):
    """restic against the off-site repository, with its own password; the local repository is the source."""
    env = {
        **os.environ,
        "RESTIC_REPOSITORY": os.environ["OFFSITE_REPOSITORY"],
        "RESTIC_PASSWORD_FILE": os.environ["OFFSITE_PASSWORD_FILE"],
    }
    command = ["restic"]
    if os.getenv("OFFSITE_SFTP_COMMAND"):
        command += ["-o", "sftp.command=" + os.environ["OFFSITE_SFTP_COMMAND"]]
    return subprocess.run(command + list(args), env=env, check=True)


def offsite_copy():
    if not os.getenv("OFFSITE_REPOSITORY"):
        return False
    offsite_restic(
        "copy",
        "--from-repo",
        os.environ["RESTIC_REPOSITORY"],
        "--from-password-file",
        os.environ["RESTIC_PASSWORD_FILE"],
    )
    offsite_restic("check", data_subset())  # its data read back too, a seventh a day
    return True


def heartbeat(url):
    """Dead-man's switch: the external monitor alerts when this ping stops arriving (missing or failing backups)."""
    if not url.startswith("https://"):
        return
    import urllib.request

    try:
        urllib.request.urlopen(urllib.request.Request(url, method="GET"), timeout=10).close()
    except OSError:
        print("Backup succeeded; heartbeat ping failed")


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--work", required=True)
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args()
    if args.dry_run:
        flags = retention_args()
        retention_note = ("retention: " + " ".join(flags)) if flags else "retention: off"
        print(
            f"DRY RUN ONLY: snapshot DB, copy referenced ciphertext, restic backup/check ({retention_note}). No backup executed."
        )
        return
    backup(args.work)


if __name__ == "__main__":
    main()
