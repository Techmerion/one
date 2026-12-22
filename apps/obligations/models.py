from django.db import models
from core.models import TenantRecord
from apps.businesses.models import default_reminders


class Obligation(TenantRecord):
    title = models.CharField(max_length=180, default="", blank=True)
    action_text_enc = models.BinaryField(default=bytes, blank=True)  # the instructions, encrypted
    due_at = models.DateTimeField()
    status = models.CharField(max_length=24, default="open", blank=True)
    revision = models.PositiveIntegerField(default=1)
    acknowledged_at = models.DateTimeField(null=True, blank=True)
    submitted_at = models.DateTimeField(null=True, blank=True)
    # When the client sent the evidence the office asked for of a payment said made («Έστειλα το αποδεικτικό»).
    # From then the payment's page asks for no money: no amount and code to pay with, no «Πλήρωσα», until the
    # office itself asks for the payment again. Empty otherwise.
    proof_sent_at = models.DateTimeField(null=True, blank=True)
    verified_at = models.DateTimeField(null=True, blank=True)
    verified_by = models.ForeignKey(
        "accounts.Person", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    verification_note_enc = models.BinaryField(default=bytes, blank=True)
    next_reminder_at = models.DateTimeField(null=True, blank=True)
    # A payment: what it is for (vat, fmy, efka, income_tax,
    # enfia, other), with its amount and code encrypted like the instructions. One that tells the payroll (ΦΜΥ,
    # ΕΦΚΑ) needs the payroll right as well, as a payroll report does: `right` is "payroll" then.
    category = models.CharField(max_length=20, default="", blank=True)
    payment_enc = models.BinaryField(default=bytes, blank=True)
    right = models.CharField(max_length=20, default="tasks", blank=True)
    # The office's script's own name for a deadline it added through api/obligations/: a retry finds the first one.
    external_key = models.CharField(max_length=80, default="", blank=True)
    # The days before it when the client is reminded, as the office set them when adding it (obligations.services).
    reminder_days = models.JSONField(default=default_reminders)

    class Meta(TenantRecord.Meta):
        constraints = TenantRecord.Meta.constraints + [
            models.UniqueConstraint(
                fields=["business", "external_key"],
                condition=~models.Q(external_key=""),
                name="obligations_obligation_external_key",
            ),
        ]


class DocumentRequest(TenantRecord):
    """Documents the office asks one client for, added together, one RequestLine each («Τι χρειάζεται το γραφείο»). Its
    people with the tasks right are told once; with a due date they are reminded as for a deadline (reminder_stages),
    never after it, and the office is told once if lines are still open then (obligations/document_requests.py)."""

    created_by = models.ForeignKey(
        "accounts.Person", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    due_at = models.DateTimeField(null=True, blank=True)
    reminder_days = models.JSONField(default=list, blank=True)
    next_reminder_at = models.DateTimeField(null=True, blank=True)
    lapsed_at = models.DateTimeField(
        null=True, blank=True
    )  # its due date passed: the office told if lines were open
    # The office's automation's own name for it (POST api/office/requests/): a retry finds the first one.
    external_key = models.CharField(max_length=80, default="", blank=True)

    class Meta(TenantRecord.Meta):
        constraints = TenantRecord.Meta.constraints + [
            models.UniqueConstraint(
                fields=["business", "external_key"],
                condition=~models.Q(external_key=""),
                name="obligations_documentrequest_external_key",
            ),
        ]


class RequestLine(TenantRecord):
    """One document asked for: open until the client sends files against it ("sent") or says «Δεν υπάρχει»
    ("missing"), until the office closes it ("closed"); the office can open it again. The files are ordinary client
    files, under the relay's 30 days."""

    request = models.ForeignKey("obligations.DocumentRequest", on_delete=models.PROTECT, related_name="+")
    position = models.PositiveSmallIntegerField(default=0)
    title = models.CharField(max_length=180)
    period = models.CharField(max_length=7, default="", blank=True)
    note_enc = models.BinaryField(default=bytes, blank=True)  # the office's note, encrypted
    status = models.CharField(max_length=12, default="open", blank=True)
    # The files sent for the line as it stands: since it was asked, or since the office last opened it again.
    document_ids = models.JSONField(default=list, blank=True)
    # The files of its earlier rounds, sent before the office opened it again: kept as its history, and never an
    # answer to what is asked now. An accepted file of the first round once kept a line «Στάλθηκε» after the
    # virus check refused the replacement the office had asked for.
    earlier_ids = models.JSONField(default=list, blank=True)
    answer_enc = models.BinaryField(
        default=bytes, blank=True
    )  # the client's words with «Δεν υπάρχει», for 30 days
    answered_at = models.DateTimeField(null=True, blank=True)
    answered_by = models.ForeignKey(
        "accounts.Person", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    # «Δεν υπάρχει», when it was said and by whom, kept apart from the last answer (answered_at, answered_by): files
    # sent after it, while their virus check runs or once it refuses them, take neither its words nor their 30 days.
    # Empty on a line that never said it, and on rows from before: answered_* tell those.
    missing_at = models.DateTimeField(null=True, blank=True)
    missing_by = models.ForeignKey(
        "accounts.Person", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    closed_at = models.DateTimeField(null=True, blank=True)
    closed_by = models.ForeignKey(
        "accounts.Person", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    # One more at each close, each opening again and each answer: an answer or a close sent with an older one is a
    # page or a retry from before, refused; a close from a page that does not show the client's
    # latest answer is one of them.
    revision = models.PositiveIntegerField(default=0)
    # One more each time the virus check of one of the line's files ends. The office's page and systems carry
    # it with the revision (document_requests.mark): a page that showed a file «Ελέγχεται» does not close the
    # line over what the check found since. The client's own forms carry the
    # revision alone, so a second file is not refused because the first one's check ended meanwhile.
    checked = models.PositiveIntegerField(default=0)
    # How the office closed it: "received" (it has the client's files), "missing" (it read «Δεν υπάρχει»), or
    # "dropped" (it needs the document no longer, and received nothing). Empty while not closed, and on lines
    # closed before this was kept.
    closed_as = models.CharField(max_length=12, default="", blank=True)
