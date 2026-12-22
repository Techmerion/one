from django.db import migrations, models


def number_deliveries(apps, schema_editor):
    """Each client's deliveries take their numbers in the order they were received: by time, then by id, the only
    order the rows kept until now. Per client, inside its own row-level scope (as numbers 0006)."""
    with schema_editor.connection.cursor() as cursor:
        cursor.execute("SELECT id FROM service_business_directory() ORDER BY id")
        business_ids = [row[0] for row in cursor.fetchall()]
        for business_id in business_ids:
            cursor.execute("SELECT set_config('app.business_id', %s, true)", [str(business_id)])
            cursor.execute(
                "UPDATE publishing_submission AS s SET sequence = o.n FROM ("
                "SELECT id, row_number() OVER (ORDER BY created_at, id) AS n "
                "FROM publishing_submission WHERE business_id = %s) AS o "
                "WHERE s.id = o.id AND s.business_id = %s",
                [business_id, business_id],
            )
        cursor.execute("SELECT set_config('app.business_id', '', true)")


def empty_waiting_exports(cursor, business_id):
    """One client's pass (the tests run it too): what was read from each export still in its checks or waiting for a
    person's yes is emptied."""
    cursor.execute(
        "UPDATE publishing_submission SET figures_enc = ''::bytea WHERE business_id = %s "
        "AND status IN ('awaiting_ai', 'ready') AND octet_length(figures_enc) > 0",
        [business_id],
    )


def read_waiting_exports_again(apps, schema_editor):
    """The figures of a numbers export still in its checks, or waiting for a person's yes, were read by the parser
    as it was: a value too many in a row moved every amount after it one column on, and publication takes the
    figures as they were read then (numbers.import_published). They are read again from the file itself before
    anything is published: emptied here, filled by the first sweep (publishing.backfill_figures), which stops an
    export the rule of now refuses, and until then publication refuses the export as one never read
    (numbers_not_prepared). Exports already published are not touched."""
    with schema_editor.connection.cursor() as cursor:
        cursor.execute("SELECT id FROM service_business_directory() ORDER BY id")
        business_ids = [row[0] for row in cursor.fetchall()]
        for business_id in business_ids:
            cursor.execute("SELECT set_config('app.business_id', %s, true)", [str(business_id)])
            empty_waiting_exports(cursor, business_id)
        cursor.execute("SELECT set_config('app.business_id', '', true)")


class Migration(migrations.Migration):
    dependencies = [
        ("audit", "0004_office_alerts_and_directory"),
        ("publishing", "0006_version_withdrawal"),
    ]

    operations = [
        migrations.AddField(
            model_name="submission",
            name="sequence",
            field=models.BigIntegerField(null=True),
        ),
        migrations.AddField(
            model_name="submission",
            name="month_enc",
            field=models.BinaryField(blank=True, default=bytes),
        ),
        migrations.AddField(
            model_name="submission",
            name="month_key",
            field=models.CharField(blank=True, default="", max_length=64),
        ),
        migrations.RunPython(number_deliveries, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="submission",
            name="sequence",
            field=models.BigIntegerField(),
        ),
        migrations.AddConstraint(
            model_name="submission",
            constraint=models.UniqueConstraint(
                fields=("business", "sequence"), name="publishing_submission_sequence"
            ),
        ),
        migrations.RunPython(read_waiting_exports_again, migrations.RunPython.noop),
    ]
