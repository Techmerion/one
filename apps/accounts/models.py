import uuid
from django.contrib.auth.models import AbstractUser
from django.db import models


class Person(AbstractUser):
    email = models.EmailField(unique=True)
    # The terms this person accepted at activation (version and time); a newer version is asked for again.
    terms_version = models.CharField(max_length=20, default="", blank=True)
    terms_accepted_at = models.DateTimeField(null=True, blank=True)
    # The office's assistant, «Βοηθός γραφείου» (core/office_api.py): a member of staff that is no person. It acts
    # only through the office's keys; it is never invited, never signs in and gets no notices.
    agent = models.BooleanField(default=False)

    def __str__(self):
        return f"Person:{self.pk}"


class Device(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    person = models.ForeignKey(Person, on_delete=models.PROTECT, related_name="+")
    label = models.CharField(max_length=120)
    # "pin": the six digits the person chose at activation. "webauthn": a passkey device from
    # before then, locked when the PIN came (migration 0021); its three passkey fields below are kept, unused.
    key_type = models.CharField(max_length=20)
    credential_id = models.TextField(unique=True, null=True)
    public_key = models.BinaryField(null=True)
    sign_count = models.PositiveBigIntegerField(default=0)
    # Digest of the device key cookie set at activation: sign-in needs the PIN AND this cookie, so the PIN opens
    # nothing on a phone or computer that was not activated with its own link.
    pin_hash = models.CharField(max_length=64, default="", blank=True)
    # The PIN itself: Django's password record (scrypt) of a digest of the device key's secret and the six digits
    # (services.pin_record, pin_digest). Without the device's cookie, which the server never keeps, a copy of the
    # database cannot try the million PINs.
    passcode_hash = models.CharField(max_length=255, default="", blank=True)
    # Wrong PINs in a row; the fifth locks the device (services.PIN_TRIES), a right one starts the count again.
    passcode_failures = models.PositiveSmallIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    last_used_at = models.DateTimeField(null=True)
    revoked_at = models.DateTimeField(null=True)
    # Its first use after activation (core.http.authenticated_device): until then its link may start over, as its key
    # may have been lost with the activation's last answer (accounts.services._never_used).
    confirmed_at = models.DateTimeField(null=True)
    # Made or locked («Κλείδωμα»), which changes every client of its person: the change ("device_activated",
    # "device_replaced", "device_locked") still to record at the others and tell their owners
    # (services.recorded_elsewhere; the sweep finishes what a restart left).
    unrecorded = models.CharField(max_length=20, default="", blank=True)
    # Made with a link a client's owner gave (Invitation.client_issued): the owner saw that link and may have used it,
    # so the key stops when its person joins another client (services._office_takes_over).
    client_made = models.BooleanField(default=False)

    def __str__(self):
        return f"Device:{self.pk}"


class Invitation(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    business_id = models.UUIDField()
    person = models.ForeignKey(Person, on_delete=models.PROTECT, related_name="+")
    token_hash = models.CharField(max_length=64, unique=True)
    role = models.CharField(max_length=20, default="helper")
    rights = models.JSONField(default=list)
    expires_at = models.DateTimeField()
    used_at = models.DateTimeField(null=True)
    revoked_at = models.DateTimeField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    # A replacement (the office's, or an administrator's recovery): activating it locks the person's earlier devices.
    replaces_devices = models.BooleanField(default=False)
    # Given by a client's owner, not the office (services.invite): it never activates someone who is at another client.
    client_issued = models.BooleanField(default=False)
    # The device this link activated, and where and from which browser the link was used: the
    # office sees it if a client reports that the link did not work, and a second use names that address. The
    # device keeps none of its own: its first link has it.
    device = models.ForeignKey(Device, on_delete=models.SET_NULL, null=True, related_name="+")
    used_ip = models.GenericIPAddressField(null=True, blank=True)
    used_agent = models.CharField(max_length=200, default="", blank=True)
    # The invitation email: when it went and what the mail server said (sent, failed, unknown, or
    # local in development). Never the link itself, which is not stored.
    emailed_at = models.DateTimeField(null=True, blank=True)
    email_status = models.CharField(max_length=12, default="", blank=True)

    class Meta:
        # People page, pending-link lookups and revocations filter by business_id ordered newest first.
        indexes = [
            models.Index(fields=["business_id", "-created_at"], name="accounts_inv_business_created"),
        ]


class Activation(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    invitation = models.ForeignKey(Invitation, on_delete=models.PROTECT, related_name="+")
    browser_hash = models.CharField(max_length=64)
    terms_version = models.CharField(max_length=20, default="")
    expires_at = models.DateTimeField()
    consumed_at = models.DateTimeField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)


class ServiceCredential(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=120)
    token_hash = models.CharField(max_length=64, unique=True)
    business_ids = models.JSONField(default=list)
    scopes = models.JSONField(default=list)
    expires_at = models.DateTimeField()
    revoked_at = models.DateTimeField(null=True)
    last_seen_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    # A worker credential (worker:claim only) that follows a firm: each business the firm creates later is added to
    # business_ids at provisioning, so a new client is served by the AI worker without re-issuing the key.
    follows_firm = models.UUIDField(null=True, blank=True)


class RateBucket(models.Model):
    key = models.CharField(max_length=64, primary_key=True)
    count = models.PositiveIntegerField(default=0)
    reset_at = models.DateTimeField()


class ChannelBinding(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    person = models.ForeignKey(Person, on_delete=models.PROTECT, related_name="+")
    business_id = models.UUIDField()
    channel = models.CharField(max_length=20)
    address_enc = models.BinaryField()
    address_hash = models.CharField(max_length=64, unique=True)
    device = models.ForeignKey(Device, on_delete=models.PROTECT, null=True, related_name="+")
    revoked_at = models.DateTimeField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)
