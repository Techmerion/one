from django.db import migrations


def bind_client(cursor, business_id):
    """One client's approvals asked before requests kept their report version (0005), inside its row-level scope:
    each about a file that was published as a report is bound to that version. The ones still waiting on a version
    another has replaced then end in the first sweep after the upgrade, with their record in the client's audit
    trail and the office told (approvals.retire_stale); until then their notices go no more and an answer is
    refused."""
    cursor.execute(
        "UPDATE approvals_approval a SET report_id = ("
        "SELECT v.id FROM publishing_version v WHERE v.business_id = a.business_id "
        "AND v.document_id = a.document_id ORDER BY v.number DESC LIMIT 1) "
        "WHERE a.business_id = %s AND a.report_id IS NULL AND a.document_id IS NOT NULL AND EXISTS ("
        "SELECT 1 FROM publishing_version v WHERE v.business_id = a.business_id "
        "AND v.document_id = a.document_id)",
        [business_id],
    )


def bind_reports(apps, schema_editor):
    """Each client's inside its own row-level scope (as numbers 0006)."""
    with schema_editor.connection.cursor() as cursor:
        cursor.execute("SELECT id FROM service_business_directory() ORDER BY id")
        for business_id in [row[0] for row in cursor.fetchall()]:
            cursor.execute("SELECT set_config('app.business_id', %s, true)", [str(business_id)])
            bind_client(cursor, business_id)
        cursor.execute("SELECT set_config('app.business_id', '', true)")


class Migration(migrations.Migration):
    dependencies = [
        ("approvals", "0005_report_version_and_send_code"),
        ("audit", "0004_office_alerts_and_directory"),
        ("publishing", "0007_delivery_order_and_report_figures"),
    ]

    operations = [
        migrations.RunPython(bind_reports, migrations.RunPython.noop),
    ]
