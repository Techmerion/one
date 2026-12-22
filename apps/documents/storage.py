"""Private objects are encrypted before leaving the application; no public object URLs.

Uploads are staged (encrypted and written) BEFORE the business write lock is taken, so slow storage never holds up
revocations or other writes for that business. A staged object only becomes a document when the locked transaction
commits its row; objects whose transaction rolled back are orphans, removed by `reconcile_orphans` (sweep).

What a file costs in memory while it is here, as multiples of its size (the web container's budget in
config/settings.py counts on them; tests/rules/test_capacity.py measures them):
  staging an upload   3x  the request's temporary file (in /tmp, which is memory there), the plain bytes and the
  envelope;
                          the plain bytes are dropped before storage is written, which may hold parts of its own
  reading an object   2x  the stored envelope and the plain bytes; 1x once it is returned"""

import secrets
import uuid
from dataclasses import dataclass, replace
from datetime import timedelta
from django.conf import settings
from django.core.files.base import ContentFile
from django.core.files.storage import storages
from django.utils import timezone
from core.runtime import crypto
from core.errors import DomainError
from core.crypto import digest
from core.validation import OVER_LIMIT


@dataclass(frozen=True)
class StagedFile:
    business_id: str
    document_id: str
    name: str
    mime: str
    sha256: str
    size: int
    storage_key: str


def _sealed(raw, name, business_id):
    """The checks and the encryption: what the file is (its storage key still empty) and its envelope."""
    from core.validation import detect_type, safe_filename

    if len(raw) > settings.MAX_UPLOAD_BYTES:
        raise DomainError("upload_too_large", OVER_LIMIT, 413)
    name = safe_filename(name)
    mime = detect_type(name, raw)
    business_id = str(uuid.UUID(str(business_id)))
    document_id = str(uuid.uuid4())
    ciphertext = crypto().seal(raw, "document", business_id, document_id)
    return StagedFile(business_id, document_id, name, mime, digest(raw), len(raw), ""), ciphertext


def _stored(staged, ciphertext):
    key = storages["default"].save(f"{staged.business_id}/{secrets.token_hex(24)}", ContentFile(ciphertext))
    return replace(staged, storage_key=key)


def stage_bytes(raw, name, business_id):
    """Encrypt and store raw bytes for a future document. No database access, so no lock is needed or held."""
    return _stored(*_sealed(raw, name, business_id))


def _whole(upload):
    """The upload's bytes as one object. Its pieces are dropped as this returns: they stayed alive beside the joined
    copy for as long as the file was encrypted and stored."""
    parts = []
    size = 0
    for part in upload.chunks():
        size += len(part)
        if size > settings.MAX_UPLOAD_BYTES:
            raise DomainError("upload_too_large", OVER_LIMIT, 413)
        parts.append(part)
    return b"".join(parts)


def stage_upload(upload, business_id):
    raw = _whole(upload)
    staged, ciphertext = _sealed(raw, upload.name, business_id)
    del raw  # only the envelope is needed while storage is written, which can be slow
    return _stored(staged, ciphertext)


def read_object(document):
    with storages["default"].open(document.storage_key, "rb") as stream:
        ciphertext = stream.read(settings.MAX_UPLOAD_BYTES + 512)
    raw = crypto().open(ciphertext, "document", str(document.business_id), str(document.id))
    del ciphertext  # not kept beside the plain bytes while they are hashed
    if len(raw) != document.size or digest(raw) != document.sha256:
        raise DomainError("stored_file_integrity_failure", status=409)
    return raw


def reconcile_orphans(business_id, older_than=timedelta(hours=6)):
    """Delete staged objects of this business that no document row references (their transaction rolled back).
    Storage listing and deletion run with no transaction open; only the reference query is a short tenant
    transaction. Only objects older than `older_than` are considered, so an upload whose transaction is still in
    flight is never touched."""
    from core.tenancy import tenant_context
    from .models import Document

    storage = storages["default"]
    prefix = str(uuid.UUID(str(business_id)))
    try:
        _dirs, names = storage.listdir(prefix)
    except FileNotFoundError:
        return 0
    with tenant_context(
        business_id
    ):  # references first: referenced objects never cost a remote metadata call
        known = set(
            Document.objects.filter(storage_key__startswith=prefix + "/").values_list(
                "storage_key", flat=True
            )
        )
    cutoff = timezone.now() - older_than
    old = [
        key
        for key in (f"{prefix}/{name}" for name in names)
        if key not in known and storage.get_modified_time(key) < cutoff
    ]
    if not old:
        return 0
    with tenant_context(business_id):  # and again just before deleting
        known = set(Document.objects.filter(storage_key__in=old).values_list("storage_key", flat=True))
    removed = 0
    for key in old:
        if key not in known:
            storage.delete(key)
            removed += 1
    return removed
