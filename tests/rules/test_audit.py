"""AUDIT-01 and AUDIT-03: every security action leaves a record, which the runtime role can never change or remove;
the hash chain shows any change, gap or reordering; and checking it need not hold the whole history at once.
AUDIT-02 (writers at once) is in tests/races."""

import uuid
import pytest
from django.db import DatabaseError, connection, transaction
from django.db.models.query import QuerySet
from core.crypto import canonical, digest
from core.tenancy import tenant_context
from apps.audit.models import AuditEvent
from apps.audit.services import record, verify_chain
from tests.support.acts import post
from tests.support.ceremony import JSON
from tests.support.content import report
from tests.support.defects import given


def chain(cast, events=4):
    """A business's chain of `events` synthetic records, oldest first."""
    with tenant_context(cast.A.id):
        for number in range(events):
            record("synthetic.event", uuid.uuid4(), cast.owner_a, {"number": number})
        return list(AuditEvent.objects.order_by("sequence"))


class Rows(list):
    """Stands in for the ordered table, so the check can be shown a history the database itself would refuse."""

    def iterator(self, chunk_size=None):
        return iter(self)


def checked(monkeypatch, cast, rows):
    monkeypatch.setattr(AuditEvent.objects, "order_by", lambda *fields: Rows(rows))
    with tenant_context(cast.A.id):
        return verify_chain()


def rehashed(event, previous):
    """`event` rewritten by someone who also recomputed its hash."""
    event.previous_hash = previous
    event.entry_hash = digest(
        canonical(
            {
                "event": event.event,
                "object_id": event.object_id,
                "actor": event.actor_id,
                "actor_kind": event.actor_kind,
                "sequence": event.sequence,
                "previous_hash": event.previous_hash,
                "metadata": event.metadata,
            }
        )
    )
    return event


# AUDIT-01: security actions are recorded -------------------------------------------------------------------------


def security_changed(cast):
    return (
        post(cast, "admin", "office/admin/security/", {"downloads_paused": False}),
        "security.changed",
        "admin",
    )


def rights_changed(cast):
    path = f"people/{cast.members[('helper', 'A')].id}/rights/"
    return post(cast, "owner_a", path, {"rights": ["documents"]}), "membership.updated", "owner_a"


def device_shut_out(cast):
    return post(cast, "owner_a", f"devices/{cast.devices['rep'].id}/revoke/"), "device.revoked", "owner_a"


def report_read(cast):
    version = report(cast.A)
    return cast.client("rep").get(cast.page(cast.A, f"numbers/{version.id}/")), "publication.read", "rep"


def file_downloaded(cast):
    version = report(cast.A)
    response = cast.client("rep").get(
        cast.page(cast.A, f"documents/{version.document_id}/download/"), headers=JSON
    )
    return response, "document.download", "rep"


def approval_decided(cast):
    asked = post(
        cast,
        "admin",
        "approvals/create/",
        {"approver": cast.owner_a.pk, "kind": "internal", "title": "SYNTHETIC", "description": "SYNTHETIC"},
    ).json()["id"]
    decided = post(cast, "owner_a", f"approvals/{asked}/decide/", {"decision": "rejected", "version": 1})
    return decided, "approval.rejected", "owner_a"


def decision_confirmed(cast):
    proposed = post(
        cast, "admin", "office/decisions/", {"title": "SYNTHETIC", "proposal": "SYNTHETIC"}
    ).json()["id"]
    return (
        post(cast, "owner_a", f"decisions/{proposed}/confirm/", {"version": 1}),
        "decision.confirmed",
        "owner_a",
    )


@pytest.mark.parametrize(
    "action",
    [
        security_changed,
        rights_changed,
        device_shut_out,
        report_read,
        file_downloaded,
        approval_decided,
        decision_confirmed,
    ],
    ids=lambda action: action.__name__,
)
def test_a_security_action_leaves_a_record_naming_who_did_it(cast, action):
    response, event, who = action(cast)
    assert response.status_code in (200, 201), response.content
    with tenant_context(cast.A.id):
        assert AuditEvent.objects.filter(event=event, actor=cast.people[who]).count() == 1
        assert verify_chain()["valid"]


def test_only_the_office_checks_the_chain(cast):
    chain(cast)
    verify = cast.page(cast.A, "office/audit/verify/")
    assert cast.client("owner_a").get(verify, headers=JSON).status_code == 403
    response = cast.client("admin").get(verify, headers=JSON)
    assert response.status_code == 200 and response.json()["valid"] and response.json()["checked"] == 4


# AUDIT-01: append only -------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE audit_auditevent SET event = 'rewritten'",
        "DELETE FROM audit_auditevent",
        "TRUNCATE audit_auditevent",
    ],
)
def test_the_runtime_role_can_neither_change_nor_remove_a_record(cast, statement):
    before = [(event.id, event.event, event.entry_hash) for event in chain(cast)]
    with tenant_context(cast.A.id):
        with pytest.raises(DatabaseError), transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(statement)
        assert [
            (event.id, event.event, event.entry_hash) for event in AuditEvent.objects.order_by("sequence")
        ] == before


def test_the_models_own_update_and_delete_are_refused_too(cast):
    first = chain(cast, 1)[0]
    with tenant_context(cast.A.id):
        with pytest.raises(DatabaseError), transaction.atomic():
            AuditEvent.objects.filter(id=first.id).update(metadata={})
        with pytest.raises(DatabaseError), transaction.atomic():
            AuditEvent.objects.filter(id=first.id).delete()
        assert AuditEvent.objects.get(id=first.id).entry_hash == first.entry_hash


# AUDIT-03: the chain shows tampering -------------------------------------------------------------------------------


def test_an_untouched_chain_checks_out_to_its_last_record(cast):
    events = chain(cast)
    with tenant_context(cast.A.id):
        assert verify_chain() == {"valid": True, "checked": 4, "head": events[-1].entry_hash}


def altered(event):
    event.metadata = {**event.metadata, "number": 99}
    return event


def changed(events):
    altered(events[1])
    return events


def renamed(events):
    events[1].event = "synthetic.other"
    return events


def removed(events):
    return events[:1] + events[2:]


def reordered(events):
    return [events[0], events[2], events[1], events[3]]


def rewritten_with_its_hash(events):
    rehashed(altered(events[1]), events[0].entry_hash)
    return events


@pytest.mark.parametrize(
    "tamper",
    [changed, renamed, removed, reordered, rewritten_with_its_hash],
    ids=lambda tamper: tamper.__name__,
)
def test_a_changed_missing_or_moved_record_breaks_the_chain(cast, monkeypatch, tamper):
    assert checked(monkeypatch, cast, tamper(chain(cast)))["valid"] is False


@pytest.mark.parametrize("tail", ["cut", "rewritten"])
def test_a_cut_or_rewritten_end_shows_only_against_the_head_kept_elsewhere(cast, monkeypatch, tail):
    """Why verify_audit asks for the printed heads to be kept outside the database."""
    events = chain(cast)
    head = events[-1].entry_hash
    if tail == "cut":
        events = events[:-1]
    else:
        rehashed(altered(events[-1]), events[-2].entry_hash)
    result = checked(monkeypatch, cast, events)
    assert result["valid"] and result["head"] != head


# Cost: checking does not hold everything -----------------------------------------------------------------


def test_checking_the_chain_streams_the_history(cast, monkeypatch):
    chain(cast)
    cached = []
    fetch_all = QuerySet._fetch_all

    def watched(queryset):
        if queryset.model is AuditEvent and queryset._result_cache is None:
            cached.append(queryset.query.order_by)
        return fetch_all(queryset)

    monkeypatch.setattr(QuerySet, "_fetch_all", watched)
    with tenant_context(cast.A.id):
        given(verify_chain()["valid"], "the chain checks out")
    assert cached == []
