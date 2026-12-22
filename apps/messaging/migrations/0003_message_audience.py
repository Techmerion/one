from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("messaging", "0002_message_release"), ("audit", "0002_rls_and_immutability")]
    operations = [
        migrations.AddField(
            model_name="message", name="audience_rights", field=models.JSONField(default=list, blank=True)
        ),
        migrations.AddField(
            model_name="message",
            name="audience_person",
            field=models.ForeignKey(
                "accounts.Person", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
            ),
        ),
        migrations.AddField(
            model_name="message",
            name="reply_to",
            field=models.ForeignKey(
                "messaging.Message", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
            ),
        ),
        migrations.RunSQL(
            "ALTER TABLE messaging_message ADD CONSTRAINT messaging_reply_same_business FOREIGN KEY (business_id,reply_to_id) REFERENCES messaging_message(business_id,id) DEFERRABLE INITIALLY DEFERRED",
            reverse_sql="ALTER TABLE messaging_message DROP CONSTRAINT messaging_reply_same_business",
        ),
    ]
