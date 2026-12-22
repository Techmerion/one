import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("numbers", "0006_encrypt_figures"),
        ("publishing", "0007_delivery_order_and_report_figures"),
    ]

    operations = [
        migrations.AddField(
            model_name="monthfigures",
            name="report",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to="publishing.submission",
            ),
        ),
        # The delivery is of the figures' own client, as every link between a client's rows (audit 0002).
        migrations.RunSQL(
            "ALTER TABLE numbers_monthfigures ADD CONSTRAINT numbers_report_same_business FOREIGN KEY (business_id,report_id) REFERENCES publishing_submission(business_id,id) DEFERRABLE INITIALLY DEFERRED",
            reverse_sql="ALTER TABLE numbers_monthfigures DROP CONSTRAINT numbers_report_same_business",
        ),
    ]
