"""Moving stored content from an old data key to the current one (the `rekey_data` command; CRYPTO-05).

Everything sealed by core/crypto.py is either an encrypted column (FIELDS: model, column, purpose) or a file's stored
object (apps/documents/storage.py). Each is opened as what it was sealed for (purpose, business, object id) and sealed
again under the current key with the same three, so an item still opens only as itself. Nothing else is touched: a
file's sha256 and size are of its content, the office archive's envelope is built from the content, and the audit
chain holds no ciphertext, so none of them changes.

How it stays safe on a live server:
- one short transaction per page of rows, inside the client's own space (tenant_context) and under its lock, as
  every writer there; a column is replaced only if it still holds the bytes that were read, so a change made meanwhile
  is never overwritten (it is counted and met again on the next pass);
- a file's new object is written beside the old one, read back and opened, and only then does the row point to it;
  the old object is never deleted here: unreferenced, it leaves with the sweep's next orphan pass (hourly; its six
  hours of grace count from when an object was written), so a download already reading it finishes and one that
  read the row a moment before that pass is asked again. Storage is read and written outside any transaction
  (JOB-02);
- stopped at any point, nothing is lost and nothing is half-written: run it again and what is already under the
  current key is skipped;
- it prints counts, table names and key ids only, never content, never a key.

It runs as techmerion_worker (the service directory lists the businesses, the closed ones too). That role's table
rights are the application's own, which already write every one of these columns, so no new grant is needed."""

import secrets
from cryptography.exceptions import InvalidTag
from django.apps import apps
from django.core.files.base import ContentFile
from django.db import transaction
from .crypto import digest, envelope_key_id
from .models import TenantRecord
from .runtime import crypto
from .tenancy import tenant_context

# Every encrypted column: (model, column, the purpose it is sealed for). The business is the row's own and the object
# id is the row's id, everywhere. A new encrypted column is added here, or tests/rules/test_rekey.py fails.
FIELDS = (
    ("accounts.ChannelBinding", "address_enc", "channel"),
    ("ai_jobs.AIJob", "input_enc", "ai-input"),
    ("ai_jobs.KnowledgeItem", "body_enc", "knowledge"),
    ("approvals.Approval", "authorisation_enc", "approval-authorisation"),
    ("approvals.Approval", "comment_enc", "approval-comment"),
    ("approvals.Approval", "description_enc", "approval"),
    ("businesses.OfficeAlert", "note_enc", "office-alert-note"),
    ("decisions.Decision", "proposal_enc", "decision"),
    ("documents.Document", "text_enc", "document-text"),
    ("messaging.DraftReply", "body_enc", "draft"),
    ("messaging.InternalNote", "body_enc", "internal-note"),
    ("messaging.Message", "body_enc", "message"),
    ("notifications.Notification", "delivery_payload_enc", "notification"),
    ("numbers.Dataset", "figures_enc", "dataset-figures"),
    ("numbers.MonthFigures", "figures_enc", "month-figures"),
    ("obligations.Obligation", "action_text_enc", "obligation"),
    ("obligations.Obligation", "payment_enc", "obligation-payment"),
    ("obligations.Obligation", "verification_note_enc", "obligation-note"),
    ("obligations.RequestLine", "answer_enc", "request-answer"),
    ("obligations.RequestLine", "note_enc", "request-note"),
    ("publishing.Submission", "figures_enc", "submission-figures"),
    ("publishing.Submission", "metadata_enc", "submission"),
    ("publishing.Submission", "month_enc", "submission-month"),
    ("publishing.Submission", "review_note_enc", "submission-review-note"),
    ("publishing.Version", "change_note_enc", "version-change-note"),
    ("publishing.Version", "script_enc", "version-script"),
    ("publishing.Version", "summary_enc", "version-summary"),
    ("publishing.Version", "withdrawal_note_enc", "version-withdrawal-note"),
    ("updates.UpdateItem", "body_enc", "update"),
    ("updates.UpdateItem", "match_reason_enc", "update-reason"),
)
OBJECTS = "documents.Document.object"  # how the files' stored objects are named in the counts
PAGE = 20  # rows in one transaction: an extracted text is up to a million characters


class Tally:
    """What a pass found and did, as numbers."""

    def __init__(self, current):
        self.current = current
        self.items = {}  # where: {key id: how many}
        self.unreadable = {}  # where: how many could not be opened as what they are (they are never touched)
        self.rekeyed = self.changed = self.leaving = self.missing = 0
        self.failed = []  # businesses a pass stopped at, by the error's type

    def seen(self, where, key_id):
        found = self.items.setdefault(where, {})
        found[key_id] = found.get(key_id, 0) + 1

    def refused(self, where):
        self.unreadable[where] = self.unreadable.get(where, 0) + 1

    def by_key(self):
        total = {}
        for found in self.items.values():
            for key_id, count in found.items():
                total[key_id] = total.get(key_id, 0) + count
        return dict(sorted(total.items()))

    def clean(self):
        """Nothing depends on any key but the current one, and everything could be read to say so."""
        return (
            not self.failed
            and not self.unreadable
            and not self.leaving
            and set(self.by_key()) <= {self.current}
        )

    def summary(self):
        return {
            "current": self.current,
            "by_key": self.by_key(),
            "items": {where: dict(sorted(found.items())) for where, found in sorted(self.items.items())},
            "rekeyed": self.rekeyed,
            "changed_meanwhile": self.changed,
            "unreadable": dict(sorted(self.unreadable.items())),
            "purged_files_still_leaving": self.leaving,
            "files_without_object": self.missing,
            "failed_businesses": len(self.failed),
            "failures": sorted(set(self.failed)),
            "clean": self.clean(),
        }


def _key_id(blob):
    try:
        return envelope_key_id(blob)
    except ValueError:
        return None


def _column(tally, model, field, purpose, business_id, apply):
    """One encrypted column, for one business (None: every row of a table that is not a client's own space), a page of
    rows at a time by id."""
    from apps.audit.services import lock_audit_chain

    tenant = issubclass(model, TenantRecord)
    where = f"{model._meta.label}.{field}"
    envelope = crypto()
    last = None
    while True:
        with tenant_context(business_id) if tenant else transaction.atomic():
            if apply and tenant:
                lock_audit_chain()  # as every writer in this client's space: none reads a row here and saves it later
            rows = model.objects.exclude(**{field: b""}).order_by("pk")
            if not tenant and business_id is not None:
                rows = rows.filter(business_id=business_id)
            if last is not None:
                rows = rows.filter(pk__gt=last)
            page = list(rows.values_list("pk", "business_id", field)[:PAGE])
            for pk, owner, value in page:
                blob = bytes(value)
                key_id = _key_id(blob)
                if key_id is None:
                    tally.refused(where)
                    continue
                tally.seen(where, key_id)
                try:
                    plain = envelope.open(blob, purpose, str(owner), str(pk))
                except (
                    InvalidTag,
                    ValueError,
                ):  # a key no longer in the ring, or not what the row says it is
                    tally.refused(where)
                    continue
                if key_id == envelope.current or not apply:
                    continue
                sealed = envelope.seal(plain, purpose, str(owner), str(pk))
                if envelope.open(sealed, purpose, str(owner), str(pk)) != plain:
                    raise RuntimeError("A sealed copy did not open")
                # Only over the bytes that were read: whatever wrote the row meanwhile wins.
                if model.objects.filter(pk=pk, **{field: blob}).update(**{field: sealed}):
                    tally.rekeyed += 1
                else:
                    tally.changed += 1
        if len(page) < PAGE:
            return
        last = page[-1][0]


def _read(storage, key):
    with storage.open(key, "rb") as stream:
        return stream.read()


def _objects(tally, business_id, apply):
    """The stored objects of one business's files. Storage I/O outside any transaction; the row is moved to the new
    object in a short one, under the business lock, and only if it still names the object that was read."""
    from django.core.files.storage import storages
    from apps.audit.services import lock_audit_chain
    from apps.documents.models import Document

    storage, envelope = storages["default"], crypto()
    with tenant_context(business_id):
        rows = list(
            Document.objects.filter(object_deleted_at__isnull=True)
            .order_by("pk")
            .values_list("id", "storage_key", "size", "sha256", "purged_at")
        )
    for document_id, key, size, sha256, purged_at in rows:
        try:
            blob = _read(storage, key)
        except Exception:  # noqa: BLE001 - the stores differ in what a missing object raises
            if storage.exists(key):
                raise
            if (
                not purged_at
            ):  # a file whose object is not there holds nothing under any key; it is shown, not hidden
                tally.missing += 1
            continue
        key_id = _key_id(blob)
        if purged_at:
            # Its content left the server; the object follows within the hour (relay.delete_objects) and is not moved.
            if key_id != envelope.current:
                tally.leaving += 1
            continue
        if key_id is None:
            tally.refused(OBJECTS)
            continue
        tally.seen(OBJECTS, key_id)
        names = ("document", str(business_id), str(document_id))
        try:
            raw = envelope.open(blob, *names)
        except (InvalidTag, ValueError):
            tally.refused(OBJECTS)
            continue
        del blob
        if len(raw) != size or digest(raw) != sha256:  # as read_object refuses it
            tally.refused(OBJECTS)
            continue
        if key_id == envelope.current or not apply:
            continue
        sealed = envelope.seal(raw, *names)
        del raw
        new_key = storage.save(f"{business_id}/{secrets.token_hex(24)}", ContentFile(sealed))
        try:
            back = _read(storage, new_key)
            verified = back == sealed and digest(envelope.open(back, *names)) == sha256
        except Exception:
            storage.delete(new_key)  # no row names it yet
            raise
        del sealed, back
        if not verified:
            storage.delete(new_key)
            raise RuntimeError("A stored copy did not verify")
        # From here the new object may be the one the row names: if this transaction fails, it is left alone (an
        # unreferenced one leaves with the sweep's orphan pass).
        with tenant_context(business_id):
            lock_audit_chain()
            moved = Document.objects.filter(id=document_id, storage_key=key, purged_at__isnull=True).update(
                storage_key=new_key
            )
        if moved:
            tally.rekeyed += 1  # the old object stays for readers already on their way; the sweep removes it
        else:
            storage.delete(new_key)  # purged or moved meanwhile: the row never named this copy
            tally.changed += 1


def run(business_ids, apply=False, everything=False):
    """One pass over the given businesses. `everything`: the list is every business, so the tables outside the clients'
    own spaces are covered whole. With `apply`, what is under another key is sealed again under the current one, and
    each business that had any gets one line in its audit chain. Returns the Tally."""
    from apps.audit.services import record

    tally = Tally(crypto().current)
    models = [(apps.get_model(label), field, purpose) for label, field, purpose in FIELDS]
    for business_id in business_ids:
        before = tally.rekeyed
        try:
            for model, field, purpose in models:
                if issubclass(model, TenantRecord) or not everything:
                    _column(tally, model, field, purpose, business_id, apply)
            _objects(tally, business_id, apply)
        except Exception as exc:  # noqa: BLE001 - the other businesses still go; the run ends unclean
            tally.failed.append(type(exc).__name__)
        if tally.rekeyed > before:
            try:
                with tenant_context(business_id):
                    record(
                        "data.rekeyed",
                        business_id,
                        None,
                        {"to": tally.current, "items": tally.rekeyed - before},
                        "system",
                    )
            except Exception as exc:  # noqa: BLE001
                tally.failed.append(type(exc).__name__)
    if everything:
        try:
            for model, field, purpose in models:
                if not issubclass(model, TenantRecord):
                    _column(tally, model, field, purpose, None, apply)
        except Exception as exc:  # noqa: BLE001
            tally.failed.append(type(exc).__name__)
    return tally
