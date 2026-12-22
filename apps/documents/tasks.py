from procrastinate.contrib.django import app
from core.tenancy import tenant_context
from .models import Document
from .services import scan_bytes, apply_scan, SCAN_STOPPED
from .storage import read_object
from apps.audit.services import lock_audit_chain


@app.task(queue="files")
def scan_document(business_id: str, document_id: str):
    # Read only this tenant's immutable object reference; no transaction or lock during storage/scanner I/O.
    with tenant_context(business_id):
        doc = Document.objects.filter(id=document_id).first()
        # A file the worker died on SCAN_DEATHS times is never scanned again, by a retry or a job queued before.
        if not doc or doc.scan_state != "quarantined" or doc.scan_detail == SCAN_STOPPED:
            return
        original_hash = doc.sha256
    raw = None
    try:
        raw = read_object(doc)
        state, detail = scan_bytes(raw)
    except Exception:
        state, detail = "quarantined", "storage_or_integrity_error"
    prepared = None
    if state == "clean":
        # Text extraction and export parsing are slow too: do them now, outside the lock.
        from apps.publishing.services import prepare_scan, scan_inputs

        with tenant_context(business_id):
            inputs = scan_inputs(doc)
        prepared = prepare_scan(doc, raw, inputs)  # extraction and parsing with no transaction open
    with tenant_context(business_id):
        lock_audit_chain()  # lock order rule: audit chain first (see core/http.py)
        current = Document.objects.select_for_update().filter(id=document_id).first()
        # Closed for good meanwhile: a worker that stalled past the sweep's third count does not reopen it.
        if (
            not current
            or current.sha256 != original_hash
            or current.scan_state != "quarantined"
            or current.scan_detail == SCAN_STOPPED
        ):
            return
        from apps.businesses.models import BusinessSettings

        if BusinessSettings.objects.filter(read_only=True).exists():
            # Frozen meanwhile: the file stays quarantined, and the sweep scans it again once the freeze ends.
            return
        if apply_scan(current, state, detail):
            from apps.publishing.services import after_scan

            after_scan(current, prepared)
            from apps.ai_jobs.services import after_document_scan

            after_document_scan(current)
            from core.digest import refresh_after_change

            refresh_after_change()  # a report ready for «Δημοσίευση» shows on the office's start page at once
