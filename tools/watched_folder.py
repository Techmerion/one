"""Read-only ready-bundle importer for office exports. Retries reuse publication idempotency keys.
Create all files + manifest.json, then atomically rename READY.tmp to READY. No partial folder is sent.
This command never deletes or rewrites source reports. Receipt files live in a separate state directory.
"""

import argparse
import hashlib
import json
import os
import time
from pathlib import Path
from uuid import UUID
from urllib.parse import urlsplit
import httpx
from core.validation import safe_relative, reconcile

LIMIT = 64 * 1024 * 1024


def snapshot(source):
    """The file's bytes, read no further than the upload limit."""
    with source.open("rb") as handle:
        raw = handle.read(LIMIT + 1)
    if len(raw) > LIMIT:
        raise ValueError("File exceeds upload limit")
    return raw


def load_bundle(directory):
    root = Path(directory).resolve(strict=True)
    if not (root / "READY").is_file():
        raise ValueError("Bundle is not marked READY")
    payload = json.loads(
        (root / "manifest.json").read_text(encoding="utf-8")
    )  # Greek titles on any Windows locale
    if payload.get("schema_version") != 1 or not isinstance(payload.get("publications"), list):
        raise ValueError("Invalid bundle manifest")
    UUID(payload["business_id"])
    UUID(payload["bundle_id"])
    publications = payload["publications"]
    if not 1 <= len(publications) <= 100:
        raise ValueError("Bundle must contain 1–100 publications")
    declared = []
    result = []
    for item in publications:
        rel = str(safe_relative(item["file"]))
        source = root / rel
        if source.is_symlink() or root not in source.resolve(strict=True).parents:
            raise ValueError("Symlink/path escape rejected")
        metadata = item["metadata"]
        if metadata["sha256"] != hashlib.sha256(snapshot(source)).hexdigest():
            raise ValueError("File integrity mismatch")
        declared.append(rel)
        result.append((source, metadata))
    # Compared as the manifest names them, with '/', on Windows too.
    found = [
        p.relative_to(root).as_posix()
        for p in root.rglob("*")
        if p.is_file() and p.relative_to(root).as_posix() not in {"manifest.json", "READY"}
    ]
    if not reconcile(declared, found):
        raise ValueError("Expected/actual file inventory differs; nothing sent")
    return payload, result


def look(root):
    """The bundle as the file system describes it, without reading a report: its id, and a digest of the manifest's
    bytes and each file's name, size and modification time."""
    manifest = (root / "manifest.json").read_bytes()
    entries = sorted(
        (p.relative_to(root).as_posix(), p.stat().st_size, p.stat().st_mtime_ns)
        for p in root.rglob("*")
        if p.is_file()
    )
    return str(UUID(json.loads(manifest)["bundle_id"])), hashlib.sha256(
        manifest + json.dumps(entries).encode()
    ).hexdigest()


def keep(receipt, value):
    temporary = receipt.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, indent=2), encoding="utf-8")
    temporary.replace(receipt)


def deliver(directory, base_url, token, state_dir, client=None):
    parsed = urlsplit(base_url)
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("Invalid hub origin")
    local = parsed.hostname in {"localhost", "127.0.0.1"} and os.getenv("TECHMERION_MODE") != "production"
    if parsed.scheme != "https" and not local:
        raise ValueError("HTTPS required")
    output = Path(state_dir)
    output.mkdir(parents=True, exist_ok=True)
    bundle_id, seen = look(Path(directory).resolve(strict=True))
    receipt = output / (bundle_id + ".json")
    rows = []
    done = json.loads(receipt.read_text(encoding="utf-8")) if receipt.is_file() else {}
    # Delivered in full already: not uploaded again every 15 seconds, nor read and hashed again while
    # the folder is as it was.
    if done.get("complete") and done.get("seen") == seen:
        return done["items"]
    payload, items = load_bundle(directory)
    # The whole request is compared, so a corrected title or period on the same file goes again; a receipt
    # without it goes to the server's own idempotency checks.
    envelope = hashlib.sha256(
        json.dumps(
            [payload["business_id"], [[s.name, m] for s, m in items]], sort_keys=True, ensure_ascii=False
        ).encode()
    ).hexdigest()
    if done.get("complete") and done.get("envelope") == envelope:
        keep(receipt, {**done, "seen": seen})
        return done["items"]  # the same files, touched: read once, sent never
    # What went already, in this same order: a refusal or a stop later in the bundle held the rest. Matched by place,
    # never by name and bytes: the same file for the folder and for the bank is two deliveries.
    earlier = done.get("items", []) if done.get("envelope") == envelope else []
    with (
        httpx.Client(timeout=90, follow_redirects=False, trust_env=False)
        if client is None
        else client as transport
    ):
        for index, (source, metadata) in enumerate(items):
            if index < len(earlier):
                rows.append(earlier[index])
                continue
            raw = snapshot(source)  # what goes is what was checked: a file changed since stops the rest
            if hashlib.sha256(raw).hexdigest() != metadata["sha256"]:
                raise ValueError("File changed after its check")
            response = transport.post(
                base_url.rstrip("/") + "/b/" + payload["business_id"] + "/api/import/",
                headers={"Authorization": "Bearer " + token},
                data={"metadata": json.dumps(metadata, ensure_ascii=False)},
                files={"file": (source.name, raw, "application/octet-stream")},
            )
            response.raise_for_status()
            row = response.json()
            if not row.get("id"):
                raise ValueError("Invalid import receipt")
            rows.append(
                {
                    "file": str(source.name),
                    "sha256": metadata["sha256"],
                    "submission": row["id"],
                    "state": row.get("status"),
                }
            )
            keep(
                receipt,
                {"complete": len(rows) == len(items), "envelope": envelope, "seen": seen, "items": rows},
            )
    return rows


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--root", required=True)
    p.add_argument("--state", required=True)
    p.add_argument("--once", action="store_true")
    args = p.parse_args()
    base = os.environ["TECHMERION_HUB_URL"]
    token = os.environ["TECHMERION_IMPORT_TOKEN"]
    while True:
        for marker in Path(args.root).glob("*/READY"):
            try:
                deliver(marker.parent, base, token, args.state)
            except Exception as exc:
                print("Import held:", marker.parent.name, type(exc).__name__)  # No token or document content.
        if args.once:
            return
        time.sleep(15)


if __name__ == "__main__":
    main()
