import json
from decimal import Decimal
from django.db import migrations, models


def encrypt_existing_figures(apps, schema_editor):
    from core.runtime import encrypt_text

    with schema_editor.connection.cursor() as cursor:
        cursor.execute("SELECT id FROM service_business_directory() ORDER BY id")
        business_ids = [row[0] for row in cursor.fetchall()]
        for business_id in business_ids:
            cursor.execute("SELECT set_config('app.business_id', %s, true)", [str(business_id)])
            cursor.execute("SELECT id, figures FROM numbers_dataset WHERE business_id = %s", [business_id])
            for row_id, figures in cursor.fetchall():
                if figures:
                    raw = figures if isinstance(figures, str) else json.dumps(figures, ensure_ascii=False)
                    sealed = encrypt_text(raw, "dataset-figures", business_id, row_id)
                    cursor.execute(
                        "UPDATE numbers_dataset SET figures_enc = %s WHERE id = %s AND business_id = %s",
                        [sealed, row_id, business_id],
                    )
            cursor.execute(
                "SELECT id, income, expenses, vat FROM numbers_monthfigures WHERE business_id = %s",
                [business_id],
            )
            for row_id, income, expenses, vat in cursor.fetchall():
                payload = json.dumps(
                    {
                        "income": None if income is None else str(income),
                        "expenses": str(expenses),
                        "vat": None if vat is None else str(vat),
                    },
                    separators=(",", ":"),
                )
                sealed = encrypt_text(payload, "month-figures", business_id, row_id)
                cursor.execute(
                    "UPDATE numbers_monthfigures SET figures_enc = %s WHERE id = %s AND business_id = %s",
                    [sealed, row_id, business_id],
                )
        cursor.execute("SELECT set_config('app.business_id', '', true)")


def decrypt_existing_figures(apps, schema_editor):
    from core.runtime import decrypt_text

    with schema_editor.connection.cursor() as cursor:
        cursor.execute("SELECT id FROM service_business_directory() ORDER BY id")
        business_ids = [row[0] for row in cursor.fetchall()]
        for business_id in business_ids:
            cursor.execute("SELECT set_config('app.business_id', %s, true)", [str(business_id)])
            cursor.execute(
                "SELECT id, figures_enc FROM numbers_dataset WHERE business_id = %s",
                [business_id],
            )
            for row_id, figures_enc in cursor.fetchall():
                raw_bytes = bytes(figures_enc) if figures_enc else b""
                plain = decrypt_text(raw_bytes, "dataset-figures", business_id, row_id) if raw_bytes else "{}"
                cursor.execute(
                    "UPDATE numbers_dataset SET figures = %s::jsonb WHERE id = %s AND business_id = %s",
                    [plain or "{}", row_id, business_id],
                )
            cursor.execute(
                "SELECT id, figures_enc FROM numbers_monthfigures WHERE business_id = %s",
                [business_id],
            )
            for row_id, figures_enc in cursor.fetchall():
                raw_bytes = bytes(figures_enc) if figures_enc else b""
                data = (
                    json.loads(decrypt_text(raw_bytes, "month-figures", business_id, row_id) or "{}")
                    if raw_bytes
                    else {}
                )
                income = None if data.get("income") is None else Decimal(str(data["income"]))
                expenses = Decimal("0.00") if data.get("expenses") is None else Decimal(str(data["expenses"]))
                vat = None if data.get("vat") is None else Decimal(str(data["vat"]))
                cursor.execute(
                    "UPDATE numbers_monthfigures SET income = %s, expenses = %s, vat = %s "
                    "WHERE id = %s AND business_id = %s",
                    [income, expenses, vat, row_id, business_id],
                )
        cursor.execute("SELECT set_config('app.business_id', '', true)")


class Migration(migrations.Migration):
    dependencies = [
        ("audit", "0004_office_alerts_and_directory"),
        ("numbers", "0005_quarters_and_vat"),
    ]

    operations = [
        migrations.AddField(
            model_name="dataset",
            name="figures_enc",
            field=models.BinaryField(blank=True, default=bytes),
        ),
        migrations.AddField(
            model_name="monthfigures",
            name="figures_enc",
            field=models.BinaryField(blank=True, default=bytes),
        ),
        migrations.AlterField(
            model_name="monthfigures",
            name="expenses",
            field=models.DecimalField(decimal_places=2, max_digits=14, null=True),
        ),
        migrations.RunPython(encrypt_existing_figures, decrypt_existing_figures),
        migrations.RemoveField(
            model_name="dataset",
            name="figures",
        ),
        migrations.RemoveField(
            model_name="monthfigures",
            name="income",
        ),
        migrations.RemoveField(
            model_name="monthfigures",
            name="expenses",
        ),
        migrations.RemoveField(
            model_name="monthfigures",
            name="vat",
        ),
    ]
