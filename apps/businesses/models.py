import uuid
from django.db import models
from core.models import TenantRecord


def default_reminders():
    """The days before a deadline when the client is reminded, until the office sets its own."""
    return [14, 7, 2]


class Firm(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=180, default="", blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    # The reminders a new deadline gets unless it is given its own, set in «Ρυθμίσεις γραφείου».
    reminder_days = models.JSONField(default=default_reminders)


class Business(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    firm = models.ForeignKey("businesses.Firm", on_delete=models.PROTECT, related_name="+")
    name = models.CharField(max_length=180, default="", blank=True)
    afm = models.CharField(max_length=9)
    kads = models.JSONField(default=list, blank=True)
    active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta(object):
        constraints = [
            models.UniqueConstraint(fields=["firm", "afm"], name="businesses_business_u0"),
        ]


class Membership(TenantRecord):
    person = models.ForeignKey("accounts.Person", on_delete=models.PROTECT, related_name="+")
    role = models.CharField(max_length=20, default="helper", blank=True)
    rights = models.JSONField(default=list, blank=True)
    active = models.BooleanField(default=True)
    # News and funding notices are optional; obligations, documents and messages are the service itself.
    updates_opt_out = models.BooleanField(default=False)

    class Meta(TenantRecord.Meta):
        constraints = TenantRecord.Meta.constraints + [
            models.UniqueConstraint(fields=["business", "person"], name="businesses_membership_u0"),
        ]


class BusinessSettings(TenantRecord):
    read_only = models.BooleanField(default=False)
    downloads_paused = models.BooleanField(default=False)
    ai_paused = models.BooleanField(default=False)
    # Office replies also go out spoken, in an AI voice marked as AI, without approval per message.
    voice_replies = models.BooleanField(default=False)
    channels = models.JSONField(default=list, blank=True)
    quiet_start = models.PositiveSmallIntegerField(default=21)
    quiet_end = models.PositiveSmallIntegerField(default=8)
    # Owners and representatives each keep their own conversation with the office instead of one they all read; the
    # office's messages to the whole business reach every one (messaging.services.separate).
    separate_conversations = models.BooleanField(default=False)
    # The client's numbers by month or by quarter, as the office sets it (numbers.kpis).
    figures_period = models.CharField(max_length=7, default="month")

    class Meta(TenantRecord.Meta):
        constraints = TenantRecord.Meta.constraints + [
            models.UniqueConstraint(fields=["business"], name="businesses_businesssettings_u0"),
        ]


class FirmStaff(models.Model):
    """Office capability, held per firm and separate from any per-business Membership. An office Membership on a
    business only counts while the person is active staff of THAT business's firm (core/policy.py), so neither a
    role string on a client's membership nor Person.is_staff can open another client."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    firm = models.ForeignKey("businesses.Firm", on_delete=models.PROTECT, related_name="+")
    person = models.ForeignKey("accounts.Person", on_delete=models.PROTECT, related_name="+")
    role = models.CharField(max_length=20, default="staff")  # staff | admin (admin manages clients and staff)
    active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["firm", "person"], name="businesses_firmstaff_u0"),
            # One active firm per person (core/policy.py and firm_staff() rely on it).
            models.UniqueConstraint(
                fields=["person"],
                condition=models.Q(active=True),
                name="businesses_firmstaff_one_active_firm",
            ),
        ]


class OfficeKey(models.Model):
    """A key of the office's automations and agent (core/office_api.py). It acts as the firm's assistant (Person.agent)
    with the scopes chosen when it was made, from the networks named, until it expires or is revoked. Only its hash is
    kept: the key is shown once."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    firm = models.ForeignKey("businesses.Firm", on_delete=models.PROTECT, related_name="+")
    person = models.ForeignKey("accounts.Person", on_delete=models.PROTECT, related_name="+")
    name = models.CharField(max_length=120)
    token_hash = models.CharField(max_length=64, unique=True)
    scopes = models.JSONField(default=list)
    networks = models.JSONField(
        default=list, blank=True
    )  # addresses or ranges it may be used from; none: anywhere
    created_by = models.ForeignKey("accounts.Person", on_delete=models.PROTECT, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    revoked_at = models.DateTimeField(null=True, blank=True)
    revoked_by = models.ForeignKey(
        "accounts.Person", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    last_used_at = models.DateTimeField(null=True, blank=True)


class FirmEvent(models.Model):
    """Append-only record of firm-level office changes (staff added/deactivated). Business-level changes go to that
    business's audit chain. The runtime role may not update or delete rows (deploy/grants.sql)."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    firm = models.ForeignKey("businesses.Firm", on_delete=models.PROTECT, related_name="+")
    actor = models.ForeignKey("accounts.Person", on_delete=models.PROTECT, related_name="+")
    action = models.CharField(max_length=80)
    subject = models.CharField(max_length=80)
    created_at = models.DateTimeField(auto_now_add=True)


class Heartbeat(models.Model):
    """The last time a background part of the server finished well, one row per part (core/heartbeat.py): the sweep,
    the operations report, the backup. No client data, so no tenant and no row policy; the web role only reads it and
    the worker role writes it (deploy/grants.sql), so a request can never mark the server well."""

    name = models.CharField(max_length=20, primary_key=True)
    at = models.DateTimeField()
    ok = models.BooleanField(default=True)


class OfficeAlert(TenantRecord):
    """Something stuck that a person must look at: a stalled or rejected publication, a scan that cannot run,
    a delivery whose outcome is unknown. One open alert per (kind, subject); resolving needs a note."""

    kind = models.CharField(max_length=40)
    subject_kind = models.CharField(max_length=40)
    subject_id = models.UUIDField()
    detail = models.CharField(max_length=120, default="", blank=True)
    resolved_at = models.DateTimeField(null=True, blank=True)
    resolved_by = models.ForeignKey(
        "accounts.Person", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    resolution = models.CharField(max_length=40, default="", blank=True)
    note_enc = models.BinaryField(default=bytes, blank=True)  # what the person checked

    class Meta(TenantRecord.Meta):
        constraints = TenantRecord.Meta.constraints + [
            models.UniqueConstraint(
                fields=["business", "kind", "subject_id"],
                condition=models.Q(resolved_at__isnull=True),
                name="businesses_officealert_open_u0",
            ),
        ]


class OfficeDigest(TenantRecord):
    """What waits for one member of staff at one client, counted inside the client's space with that person's rights
    there (core/digest.py): numbers only, never content. The office's start page reads every client's row in one
    query instead of entering each client (tested at 1,000). Counted
    again after every change made through a client's pages and on every sweep pass; a row counted with other rights
    than the person holds now is counted again before it is shown."""

    person = models.ForeignKey("accounts.Person", on_delete=models.PROTECT, related_name="+")
    rights = models.JSONField(default=list, blank=True)  # the rights the counts were made with
    alerts = models.PositiveIntegerField(default=0)
    tasks = models.PositiveIntegerField(default=0)
    ready = models.PositiveIntegerField(default=0)  # reports waiting for «Δημοσίευση»
    checking = models.PositiveIntegerField(default=0)  # reports still in the checks
    office = models.PositiveIntegerField(
        default=0
    )  # deadlines the client answered, for the office to complete
    late = models.PositiveIntegerField(default=0)
    soon = models.PositiveIntegerField(default=0)  # due within 7 days
    activated = models.PositiveIntegerField(default=0)  # the client's people who open it on a live device
    pending = models.PositiveIntegerField(default=0)  # invitations still valid
    lapsed = models.PositiveIntegerField(default=0)  # invitations expired unused
    # Documents asked for (obligations.RequestLine): waiting for the client, of those past their date, and answered
    # for the office to close.
    requests_open = models.PositiveIntegerField(default=0)
    requests_late = models.PositiveIntegerField(default=0)
    requests_answered = models.PositiveIntegerField(default=0)
    security = models.PositiveIntegerField(
        default=0
    )  # changes to who opens the client, last 7 days (notifications.security)
    unopened = models.PositiveIntegerField(default=0)  # the office's files nobody at the client opened yet
    unopened_until = models.DateTimeField(null=True, blank=True)  # when the first of them leaves the server
    counted_at = models.DateTimeField()

    class Meta(TenantRecord.Meta):
        constraints = TenantRecord.Meta.constraints + [
            models.UniqueConstraint(fields=["business", "person"], name="businesses_officedigest_u0"),
        ]
