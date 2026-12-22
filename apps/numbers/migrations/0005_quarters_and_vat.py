from django.db import migrations, models


class Migration(migrations.Migration):
    """Quarters beside months, the period's VAT, and income left out while it is not confirmed."""

    dependencies = [("numbers", "0004_month_figures")]
    operations = [
        migrations.AlterField(
            model_name="monthfigures",
            name="income",
            field=models.DecimalField(decimal_places=2, max_digits=14, null=True),
        ),
        migrations.AddField(
            model_name="monthfigures",
            name="vat",
            field=models.DecimalField(decimal_places=2, max_digits=14, null=True),
        ),
    ]
