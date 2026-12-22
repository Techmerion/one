import uuid
from django.db import migrations, models


class Migration(migrations.Migration):
    initial = True
    dependencies = [("accounts", "0001_initial")]
    operations = [
        migrations.CreateModel(
            name="Firm",
            fields=[
                ("id", models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)),
                ("name", models.CharField(max_length=180, default="", blank=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
            ],
            options={"constraints": []},
        ),
        migrations.CreateModel(
            name="Business",
            fields=[
                ("id", models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)),
                ("firm", models.ForeignKey("businesses.Firm", on_delete=models.PROTECT, related_name="+")),
                ("name", models.CharField(max_length=180, default="", blank=True)),
                ("afm", models.CharField(max_length=9)),
                ("kads", models.JSONField(default=list, blank=True)),
                ("size", models.CharField(max_length=40, default="", blank=True)),
                ("region", models.CharField(max_length=80, default="", blank=True)),
                ("active", models.BooleanField(default=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(fields=["firm", "afm"], name="businesses_business_u0")
                ]
            },
        ),
        migrations.CreateModel(
            name="Membership",
            fields=[
                (
                    "id",
                    models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False, serialize=False),
                ),
                (
                    "business",
                    models.ForeignKey("businesses.Business", on_delete=models.PROTECT, related_name="+"),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("retention_class", models.CharField(max_length=40, default="pending-policy")),
                ("retain_until", models.DateTimeField(null=True, blank=True)),
                ("legal_hold", models.BooleanField(default=False)),
                ("person", models.ForeignKey("accounts.Person", on_delete=models.PROTECT, related_name="+")),
                ("role", models.CharField(max_length=20, default="helper", blank=True)),
                ("rights", models.JSONField(default=list, blank=True)),
                ("active", models.BooleanField(default=True)),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=["business", "id"], name="businesses_membership_tenant_id"
                    ),
                    models.UniqueConstraint(fields=["business", "person"], name="businesses_membership_u0"),
                ]
            },
        ),
        migrations.CreateModel(
            name="BusinessSettings",
            fields=[
                (
                    "id",
                    models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False, serialize=False),
                ),
                (
                    "business",
                    models.ForeignKey("businesses.Business", on_delete=models.PROTECT, related_name="+"),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("retention_class", models.CharField(max_length=40, default="pending-policy")),
                ("retain_until", models.DateTimeField(null=True, blank=True)),
                ("legal_hold", models.BooleanField(default=False)),
                ("read_only", models.BooleanField(default=False)),
                ("downloads_paused", models.BooleanField(default=False)),
                ("ai_paused", models.BooleanField(default=False)),
                ("channels", models.JSONField(default=list, blank=True)),
                ("quiet_start", models.PositiveSmallIntegerField(default=21)),
                ("quiet_end", models.PositiveSmallIntegerField(default=8)),
                ("plan", models.JSONField(default=dict, blank=True)),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=["business", "id"], name="businesses_businesssettings_tenant_id"
                    ),
                    models.UniqueConstraint(fields=["business"], name="businesses_businesssettings_u0"),
                ]
            },
        ),
        migrations.CreateModel(
            name="DeviceAccess",
            fields=[
                (
                    "id",
                    models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False, serialize=False),
                ),
                (
                    "business",
                    models.ForeignKey("businesses.Business", on_delete=models.PROTECT, related_name="+"),
                ),
                ("device", models.ForeignKey("accounts.Device", on_delete=models.PROTECT, related_name="+")),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("retention_class", models.CharField(max_length=40, default="pending-policy")),
                ("retain_until", models.DateTimeField(null=True, blank=True)),
                ("legal_hold", models.BooleanField(default=False)),
                ("revoked_at", models.DateTimeField(null=True, blank=True)),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=["business", "id"], name="businesses_deviceaccess_tenant_id"
                    ),
                    models.UniqueConstraint(fields=["business", "device"], name="business_device_unique"),
                ]
            },
        ),
    ]
