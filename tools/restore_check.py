"""Restore a fetched backup into an ALREADY CREATED disposable restore_check_* database.
Never targets the source database. Ciphertexts are restored to a new directory, not the live bucket.
Actual second-provider credentials/service are required to perform the network restore.
"""

import argparse
import hashlib
import json
import os
import subprocess
from pathlib import Path


def restore(bundle, target_database, objects_target):
    import psycopg
    from psycopg import sql

    if not target_database.startswith("restore_check_") or target_database == os.getenv("PGDATABASE"):
        raise ValueError("Disposable restore_check_* target required")
    from core.validation import db_transport_error

    reason = db_transport_error(
        os.getenv("PGHOST", ""), os.getenv("PGSSLMODE", ""), os.getenv("PGSSLROOTCERT", "")
    )
    if reason:
        raise ValueError("Restore database transport: " + reason)
    bundle = Path(bundle)
    target = Path(objects_target)
    target.mkdir(parents=True, exist_ok=False)
    manifest = json.loads((bundle / "manifest.json").read_text())
    if manifest.get("contains_keys") is not False:
        raise ValueError("Unexpected key material declaration")
    env = {**os.environ, "PGDATABASE": target_database}
    subprocess.run(
        [
            "pg_restore",
            "--exit-on-error",
            "--no-owner",
            "--no-privileges",
            "--dbname=" + target_database,
            str(bundle / "database.dump"),
        ],
        env=env,
        check=True,
    )
    with psycopg.connect(dbname=target_database) as conn:
        conn.execute("SET row_security=off")
        for table, expected in manifest["table_counts"].items():
            actual = conn.execute(
                sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(table))
            ).fetchone()[0]
            if actual != expected:
                raise ValueError("Restored row-count mismatch: " + table)
    from core.validation import safe_relative

    for item in manifest["documents"]:
        src = bundle / "objects" / str(safe_relative(item["file"]))
        dest = target / str(safe_relative(item["storage_key"]))
        dest.parent.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256()
        with open(src, "rb") as reader, open(dest, "wb") as writer:
            for chunk in iter(lambda: reader.read(1024 * 1024), b""):
                digest.update(chunk)
                writer.write(chunk)
        if digest.hexdigest() != item["ciphertext_sha256"]:
            dest.unlink(missing_ok=True)
            raise ValueError("Restored ciphertext mismatch")
    print(
        "RESTORE CHECK PASSED: database row counts and all ciphertext hashes match. Next: reassign ownership to techmerion_owner, apply grants, check_security as the app role, then key recovery and tenant access tests."
    )


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--bundle", required=True)
    p.add_argument("--database", required=True)
    p.add_argument("--objects", required=True)
    args = p.parse_args()
    restore(args.bundle, args.database, args.objects)


if __name__ == "__main__":
    main()
