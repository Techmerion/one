from django.db import models
from core.models import TenantRecord


class KnowledgeItem(TenantRecord):
    title = models.CharField(max_length=180, default="", blank=True)
    body_enc = models.BinaryField(default=bytes, blank=True)
    approved = models.BooleanField(default=False)
    approved_by = models.ForeignKey(
        "accounts.Person", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    revision = models.PositiveIntegerField(default=1)
    # The form that made it (core/sending.py): keyed digests of its send code and of what it carried, so the same form
    # sent again after a lost answer is answered with this record.
    send_key = models.CharField(max_length=64, default="", blank=True)
    send_digest = models.CharField(max_length=64, default="", blank=True)

    class Meta(TenantRecord.Meta):
        constraints = TenantRecord.Meta.constraints + [
            models.UniqueConstraint(
                fields=["business", "send_key"],
                condition=~models.Q(send_key=""),
                name="ai_jobs_knowledgeitem_send_key",
            ),
        ]


class AutoAnswerTopic(TenantRecord):
    name = models.CharField(max_length=100, default="", blank=True)
    enabled = models.BooleanField(default=False)
    rights = models.JSONField(default=list, blank=True)
    clarification_questions = models.JSONField(default=list, blank=True)

    class Meta(TenantRecord.Meta):
        constraints = TenantRecord.Meta.constraints + [
            models.UniqueConstraint(fields=["business", "name"], name="ai_jobs_autoanswertopic_u0"),
        ]


class AIJob(TenantRecord):
    kind = models.CharField(max_length=32, default="", blank=True)
    subject_kind = models.CharField(max_length=40, default="", blank=True)
    subject_id = models.UUIDField()
    requester = models.ForeignKey(
        "accounts.Person", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    input_enc = models.BinaryField(default=bytes, blank=True)
    source_snapshot = models.JSONField(default=dict, blank=True)
    status = models.CharField(max_length=24, default="queued", blank=True)
    worker_id = models.CharField(max_length=64, default="", blank=True)
    lease_hash = models.CharField(max_length=64, default="", blank=True)
    lease_until = models.DateTimeField(null=True, blank=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    error_code = models.CharField(max_length=80, default="", blank=True)
    model = models.CharField(max_length=120, default="", blank=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    consumed_at = models.DateTimeField(null=True, blank=True)
    output_document = models.ForeignKey(
        "documents.Document", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )

    class Meta(TenantRecord.Meta):
        # Worker polling and lease recovery only care about the few queued or leased jobs, never finished history.
        indexes = [
            models.Index(
                fields=["business", "created_at"],
                condition=models.Q(status="queued"),
                name="ai_jobs_queued",
            ),
            models.Index(
                fields=["business", "lease_until"],
                condition=models.Q(status="leased"),
                name="ai_jobs_leased",
            ),
        ]
