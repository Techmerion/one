from django.db import models
from core.models import TenantRecord

PDF_REVIEW_VERSION = 1


class Deliverable(TenantRecord):
    title = models.CharField(max_length=220, default="", blank=True)
    category = models.CharField(max_length=80, default="", blank=True)
    right = models.CharField(max_length=40, default="reports", blank=True)
    source_ref = models.CharField(max_length=160, default="", blank=True)

    class Meta(TenantRecord.Meta):
        constraints = TenantRecord.Meta.constraints + [
            models.UniqueConstraint(fields=["business", "source_ref"], name="publishing_deliverable_u0"),
        ]


class Version(TenantRecord):
    deliverable = models.ForeignKey("publishing.Deliverable", on_delete=models.PROTECT, related_name="+")
    number = models.PositiveIntegerField(default=1)
    document = models.ForeignKey("documents.Document", on_delete=models.PROTECT, related_name="+")
    # The title exactly as approved in this version's envelope. Never the deliverable's first title.
    title = models.CharField(max_length=220, default="", blank=True)
    status = models.CharField(max_length=20, default="draft", blank=True)
    period = models.CharField(max_length=7, default="", blank=True)
    change_note_enc = models.BinaryField(default=bytes, blank=True)
    summary_enc = models.BinaryField(default=bytes, blank=True)
    script_enc = models.BinaryField(default=bytes, blank=True)
    script_approved_by = models.ForeignKey(
        "accounts.Person", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    publisher = models.ForeignKey(
        "accounts.Person", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    published_at = models.DateTimeField(null=True, blank=True)
    checks = models.JSONField(default=dict, blank=True)
    audio = models.ForeignKey(
        "documents.Document", on_delete=models.PROTECT, null=True, blank=True, related_name="audio_versions"
    )
    video = models.ForeignKey(
        "documents.Document", on_delete=models.PROTECT, null=True, blank=True, related_name="video_versions"
    )
    withdrawn_at = models.DateTimeField(null=True, blank=True)
    withdrawal_note_enc = models.BinaryField(default=bytes, blank=True)  # why, for the office only

    class Meta(TenantRecord.Meta):
        constraints = TenantRecord.Meta.constraints + [
            models.UniqueConstraint(
                fields=["business", "deliverable", "number"], name="publishing_version_u0"
            ),
        ]

    @property
    def display_title(self):
        # Versions published before titles were snapshotted fall back to the deliverable's title.
        return self.title or self.deliverable.title


class Submission(TenantRecord):
    metadata_enc = models.BinaryField(default=bytes, blank=True)
    document = models.ForeignKey("documents.Document", on_delete=models.PROTECT, related_name="+")
    deliverable = models.ForeignKey("publishing.Deliverable", on_delete=models.PROTECT, related_name="+")
    period = models.CharField(max_length=7, default="", blank=True)
    expected_afm = models.CharField(max_length=9, default="", blank=True)
    expected_sha256 = models.CharField(max_length=64, default="", blank=True)
    idempotency_key = models.CharField(max_length=180, default="", blank=True)
    source = models.CharField(max_length=20, default="staff", blank=True)
    auto_publish = models.BooleanField(default=False)
    status = models.CharField(max_length=24, default="received", blank=True)
    script_checks = models.JSONField(default=dict, blank=True)
    # Figures parsed from a numbers export at scan time (outside the business lock), imported on publish.
    figures_enc = models.BinaryField(default=bytes, blank=True)
    ai_checks = models.JSONField(default=dict, blank=True)
    review_note_enc = models.BinaryField(default=bytes, blank=True)
    version = models.ForeignKey(
        "publishing.Version", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    # The client's deliveries in the order they were received: each takes the next number under the client's
    # lock (services.submit). It orders the reports of a deliverable where their times cannot (two received in
    # one instant, a clock set back), and the figures that came with each.
    sequence = models.BigIntegerField()
    # The period's figures that came with this report from the office's systems (numbers.save_month, `report`),
    # sealed (purpose `submission-month`) while the report is in its checks: they reach the client's first page
    # when it is published, and leave with a report that never will be. `month_key` is a keyed digest of
    # them, kept while the file is on the server: a report has one set of figures.
    month_enc = models.BinaryField(default=bytes, blank=True)
    month_key = models.CharField(max_length=64, default="", blank=True)

    @property
    def review_required(self):
        reasons = list(self.script_checks.get("review_required") or [])
        # Pending PDFs checked before image coverage was enforced must not inherit permission to auto-publish.
        if (
            self.document.mime == "application/pdf"
            and self.script_checks.get("pdf_review_version") != PDF_REVIEW_VERSION
        ):
            reasons.append("pdf_coverage_unchecked")
        if self.ai_checks == {"skipped": "ai_off"}:  # no AI on this installation: always a person's review
            reasons.append("ai_off_review")
        return reasons

    def save(self, *args, **kwargs):
        # A report that will never be published takes the figures that waited with it, wherever it stopped: the
        # scripted checks, the AI check, the virus check, or a later report that overtook it.
        if self.status in ("exception", "superseded") and (self.month_enc or self.month_key):
            self.month_enc, self.month_key = b"", ""
            if kwargs.get("update_fields") is not None:
                kwargs["update_fields"] = [*kwargs["update_fields"], "month_enc", "month_key"]
        super().save(*args, **kwargs)

    class Meta(TenantRecord.Meta):
        constraints = TenantRecord.Meta.constraints + [
            models.UniqueConstraint(fields=["business", "idempotency_key"], name="publishing_submission_u0"),
            models.UniqueConstraint(fields=["business", "sequence"], name="publishing_submission_sequence"),
        ]
