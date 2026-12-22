import uuid
from django.db import migrations, models
import django.contrib.auth.models
import django.contrib.auth.validators
import django.utils.timezone


class Migration(migrations.Migration):
    initial = True
    dependencies = [("auth", "0012_alter_user_first_name_max_length")]
    operations = [
        migrations.CreateModel(
            name="Person",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("password", models.CharField(max_length=128, verbose_name="password")),
                ("last_login", models.DateTimeField(blank=True, null=True, verbose_name="last login")),
                (
                    "is_superuser",
                    models.BooleanField(
                        default=False,
                        help_text="Designates that this user has all permissions without explicitly assigning them.",
                        verbose_name="superuser status",
                    ),
                ),
                (
                    "username",
                    models.CharField(
                        error_messages={"unique": "A user with that username already exists."},
                        help_text="Required. 150 characters or fewer. Letters, digits and @/./+/-/_ only.",
                        max_length=150,
                        unique=True,
                        validators=[django.contrib.auth.validators.UnicodeUsernameValidator()],
                        verbose_name="username",
                    ),
                ),
                ("first_name", models.CharField(blank=True, max_length=150, verbose_name="first name")),
                ("last_name", models.CharField(blank=True, max_length=150, verbose_name="last name")),
                ("email", models.EmailField(max_length=254, unique=True)),
                (
                    "is_staff",
                    models.BooleanField(
                        default=False,
                        help_text="Designates whether the user can log into this admin site.",
                        verbose_name="staff status",
                    ),
                ),
                (
                    "is_active",
                    models.BooleanField(
                        default=True,
                        help_text="Designates whether this user should be treated as active. Unselect this instead of deleting accounts.",
                        verbose_name="active",
                    ),
                ),
                (
                    "date_joined",
                    models.DateTimeField(default=django.utils.timezone.now, verbose_name="date joined"),
                ),
                ("phone", models.CharField(max_length=30, blank=True)),
                ("phone_verified", models.BooleanField(default=False)),
                (
                    "groups",
                    models.ManyToManyField(
                        blank=True,
                        help_text="The groups this user belongs to. A user will get all permissions granted to each of their groups.",
                        related_name="user_set",
                        related_query_name="user",
                        to="auth.group",
                        verbose_name="groups",
                    ),
                ),
                (
                    "user_permissions",
                    models.ManyToManyField(
                        blank=True,
                        help_text="Specific permissions for this user.",
                        related_name="user_set",
                        related_query_name="user",
                        to="auth.permission",
                        verbose_name="user permissions",
                    ),
                ),
            ],
            options={"verbose_name": "user", "verbose_name_plural": "users", "abstract": False},
            managers=[("objects", django.contrib.auth.models.UserManager())],
        ),
        migrations.CreateModel(
            name="Device",
            fields=[
                ("id", models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)),
                ("person", models.ForeignKey("accounts.Person", on_delete=models.PROTECT, related_name="+")),
                ("label", models.CharField(max_length=120)),
                ("key_type", models.CharField(max_length=20)),
                ("credential_id", models.TextField(unique=True)),
                ("public_key", models.BinaryField()),
                ("sign_count", models.PositiveBigIntegerField(default=0)),
                ("attestation_verified", models.BooleanField(default=False)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("last_used_at", models.DateTimeField(null=True)),
                ("revoked_at", models.DateTimeField(null=True)),
            ],
            options={},
        ),
        migrations.CreateModel(
            name="Invitation",
            fields=[
                ("id", models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)),
                ("business_id", models.UUIDField()),
                ("person", models.ForeignKey("accounts.Person", on_delete=models.PROTECT, related_name="+")),
                ("token_hash", models.CharField(max_length=64, unique=True)),
                ("email", models.EmailField()),
                ("phone", models.CharField(max_length=30)),
                ("role", models.CharField(max_length=20, default="helper")),
                ("rights", models.JSONField(default=list)),
                ("expires_at", models.DateTimeField()),
                ("used_at", models.DateTimeField(null=True)),
                ("revoked_at", models.DateTimeField(null=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
            ],
            options={},
        ),
        migrations.CreateModel(
            name="Activation",
            fields=[
                ("id", models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)),
                (
                    "invitation",
                    models.ForeignKey("accounts.Invitation", on_delete=models.PROTECT, related_name="+"),
                ),
                ("browser_hash", models.CharField(max_length=64)),
                ("email_hash", models.CharField(max_length=64)),
                ("sms_hash", models.CharField(max_length=64)),
                ("email_verified_at", models.DateTimeField(null=True)),
                ("sms_verified_at", models.DateTimeField(null=True)),
                ("attempts", models.PositiveSmallIntegerField(default=0)),
                ("expires_at", models.DateTimeField()),
                ("consumed_at", models.DateTimeField(null=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
            ],
            options={},
        ),
        migrations.CreateModel(
            name="DeviceChallenge",
            fields=[
                ("id", models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)),
                ("purpose", models.CharField(max_length=20)),
                ("nonce", models.BinaryField()),
                (
                    "device",
                    models.ForeignKey(
                        "accounts.Device", on_delete=models.PROTECT, null=True, related_name="+"
                    ),
                ),
                (
                    "activation",
                    models.ForeignKey(
                        "accounts.Activation", on_delete=models.PROTECT, null=True, related_name="+"
                    ),
                ),
                ("browser_hash", models.CharField(max_length=64)),
                ("expires_at", models.DateTimeField()),
                ("consumed_at", models.DateTimeField(null=True)),
            ],
            options={},
        ),
        migrations.CreateModel(
            name="ServiceCredential",
            fields=[
                ("id", models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)),
                ("name", models.CharField(max_length=120)),
                ("token_hash", models.CharField(max_length=64, unique=True)),
                ("business_ids", models.JSONField(default=list)),
                ("scopes", models.JSONField(default=list)),
                ("expires_at", models.DateTimeField()),
                ("revoked_at", models.DateTimeField(null=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
            ],
            options={},
        ),
        migrations.CreateModel(
            name="RateBucket",
            fields=[
                ("key", models.CharField(max_length=64, primary_key=True)),
                ("count", models.PositiveIntegerField(default=0)),
                ("reset_at", models.DateTimeField()),
            ],
            options={},
        ),
        migrations.CreateModel(
            name="ChannelBinding",
            fields=[
                ("id", models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)),
                ("person", models.ForeignKey("accounts.Person", on_delete=models.PROTECT, related_name="+")),
                ("business_id", models.UUIDField()),
                ("channel", models.CharField(max_length=20)),
                ("address_enc", models.BinaryField()),
                ("address_hash", models.CharField(max_length=64, unique=True)),
                (
                    "device",
                    models.ForeignKey(
                        "accounts.Device", on_delete=models.PROTECT, null=True, related_name="+"
                    ),
                ),
                ("revoked_at", models.DateTimeField(null=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
            ],
            options={},
        ),
        migrations.CreateModel(
            name="ChannelPairing",
            fields=[
                ("id", models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)),
                ("person", models.ForeignKey("accounts.Person", on_delete=models.PROTECT, related_name="+")),
                ("business_id", models.UUIDField()),
                ("token_hash", models.CharField(max_length=64, unique=True)),
                ("expires_at", models.DateTimeField()),
                ("consumed_at", models.DateTimeField(null=True)),
            ],
            options={},
        ),
        migrations.CreateModel(
            name="InboundEvent",
            fields=[
                ("id", models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)),
                ("provider", models.CharField(max_length=20)),
                ("event_id", models.CharField(max_length=180)),
                ("received_at", models.DateTimeField(auto_now_add=True)),
                ("payload_enc", models.BinaryField(default=bytes)),
                ("status", models.CharField(max_length=24, default="received")),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(fields=["provider", "event_id"], name="inbound_provider_event")
                ]
            },
        ),
    ]
