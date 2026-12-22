"""Restore drill, last step: with the application's own keys, open every restored file. Run in the app image after
tools/restore_check.py has restored the database and copied the ciphertexts.
Prints counts only, never content."""

import argparse
import json
import os
from pathlib import Path


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--bundle", required=True)
    p.add_argument("--objects", required=True)
    args = p.parse_args()
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
    import django

    django.setup()
    from core.runtime import crypto
    from core.validation import safe_relative

    manifest = json.loads((Path(args.bundle) / "manifest.json").read_text())
    opened = 0
    for item in manifest["documents"]:
        raw = (Path(args.objects) / str(safe_relative(item["storage_key"]))).read_bytes()
        crypto().open(raw, "document", item["business_id"], item["id"])
        opened += 1  # raises on any wrong key or byte
    print(
        json.dumps(
            {
                "documents_decrypted": opened,
                "tables": len(manifest["table_counts"]),
                "rows": sum(manifest["table_counts"].values()),
            }
        )
    )


if __name__ == "__main__":
    main()
