import json
from django.db import migrations, models

EVENTS = ("request.reopened", "request.files_sent", "request.missing")


def _listed(value):
    return json.loads(value) if isinstance(value, str) else (value or [])


def _files(metadata):
    found = _listed(metadata)
    found = found.get("files") if isinstance(found, dict) else None
    return found if isinstance(found, list) else []


def reconcile_client(cursor, business_id):
    """One client's lines, inside its row-level scope, from its own audit trail:
    - «Δεν υπάρχει» said before 0011 kept its time and person apart: they are the answer's while the line stands so,
      and those of its last `request.missing` once files were sent after it;
    - the files sent before the office last opened a line again are its earlier rounds, not an answer to what is
      asked now."""
    cursor.execute(
        "UPDATE obligations_requestline SET missing_at = answered_at, missing_by_id = answered_by_id "
        "WHERE business_id = %s AND status = 'missing' AND missing_at IS NULL AND answered_at IS NOT NULL",
        [business_id],
    )
    cursor.execute(
        "SELECT object_id, event, sequence, actor_id, created_at, metadata FROM audit_auditevent "
        "WHERE business_id = %s AND event = ANY(%s) ORDER BY sequence",
        [business_id, list(EVENTS)],
    )
    trail = {}
    for object_id, event, sequence, actor_id, created_at, metadata in cursor.fetchall():
        trail.setdefault(object_id, []).append((event, sequence, actor_id, created_at, metadata))
    cursor.execute(
        "SELECT id, status, document_ids, missing_at IS NULL AND octet_length(answer_enc) > 0 "
        "FROM obligations_requestline WHERE business_id = %s",
        [business_id],
    )
    for line_id, status, document_ids, unattributed in cursor.fetchall():
        events = trail.get(str(line_id), [])
        reopened = max((seq for event, seq, *_rest in events if event == "request.reopened"), default=0)
        if status == "sent" and unattributed:
            said = [e for e in events if e[0] == "request.missing" and e[1] > reopened]
            if said:
                _event, _sequence, actor_id, created_at, _metadata = said[-1]
                cursor.execute(
                    "UPDATE obligations_requestline SET missing_at = %s, missing_by_id = %s "
                    "WHERE id = %s AND business_id = %s",
                    [created_at, actor_id, line_id, business_id],
                )
        if not reopened:
            continue
        before = {
            str(ident)
            for event, sequence, _actor, _at, metadata in events
            if event == "request.files_sent" and sequence < reopened
            for ident in _files(metadata)
        }
        held = [str(ident) for ident in _listed(document_ids)]
        earlier = [ident for ident in held if ident in before]
        if earlier:
            cursor.execute(
                "UPDATE obligations_requestline SET document_ids = %s::jsonb, "
                "earlier_ids = earlier_ids || %s::jsonb WHERE id = %s AND business_id = %s",
                [
                    json.dumps([ident for ident in held if ident not in before]),
                    json.dumps(earlier),
                    line_id,
                    business_id,
                ],
            )


def reconcile_lines(apps, schema_editor):
    """The lines that exist already, each client's inside its own row-level scope (as numbers 0006)."""
    with schema_editor.connection.cursor() as cursor:
        cursor.execute("SELECT id FROM service_business_directory() ORDER BY id")
        for business_id in [row[0] for row in cursor.fetchall()]:
            cursor.execute("SELECT set_config('app.business_id', %s, true)", [str(business_id)])
            reconcile_client(cursor, business_id)
        cursor.execute("SELECT set_config('app.business_id', '', true)")


def restore_client(cursor, business_id):
    """Lossless reverse for one client: put earlier_ids back into document_ids (preserving order, no duplicates)
    before RemoveField drops earlier_ids on a rollback."""
    cursor.execute(
        "SELECT id, earlier_ids, document_ids FROM obligations_requestline "
        "WHERE business_id = %s AND jsonb_array_length(earlier_ids) > 0",
        [business_id],
    )
    for line_id, earlier_ids, document_ids in cursor.fetchall():
        merged = []
        seen = set()
        for ident in [*_listed(earlier_ids), *_listed(document_ids)]:
            key = str(ident)
            if key not in seen:
                seen.add(key)
                merged.append(key)
        cursor.execute(
            "UPDATE obligations_requestline SET document_ids = %s::jsonb WHERE id = %s AND business_id = %s",
            [json.dumps(merged), line_id, business_id],
        )


def restore_lines(apps, schema_editor):
    with schema_editor.connection.cursor() as cursor:
        cursor.execute("SELECT id FROM service_business_directory() ORDER BY id")
        for business_id in [row[0] for row in cursor.fetchall()]:
            cursor.execute("SELECT set_config('app.business_id', %s, true)", [str(business_id)])
            restore_client(cursor, business_id)
        cursor.execute("SELECT set_config('app.business_id', '', true)")


class Migration(migrations.Migration):
    dependencies = [
        ("audit", "0004_office_alerts_and_directory"),
        ("obligations", "0011_requestline_missing_answer"),
    ]

    operations = [
        migrations.AddField(
            model_name="requestline",
            name="earlier_ids",
            field=models.JSONField(blank=True, default=list),
        ),
        migrations.AddField(
            model_name="requestline",
            name="checked",
            field=models.PositiveIntegerField(default=0),
        ),
        migrations.AddField(
            model_name="requestline",
            name="closed_as",
            field=models.CharField(blank=True, default="", max_length=12),
        ),
        migrations.RunPython(reconcile_lines, restore_lines),
    ]
