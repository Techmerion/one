"""RIGHTS-01..07: who sees what inside a business, who may change it, and what read-only mode stops."""

import json
import re
from datetime import timedelta
import pytest
from django.test import Client
from django.utils import timezone
from core.runtime import decrypt_text
from core.policy import RIGHTS
from core.tenancy import tenant_context
from apps.accounts.models import Invitation
from apps.ai_jobs.models import AIJob
from apps.approvals.models import Approval
from apps.businesses.models import Membership
from apps.audit.services import lock_audit_chain
from apps.businesses.services import raise_alert
from apps.decisions.models import Decision
from apps.documents.models import Document
from apps.messaging.models import InternalNote, Message
from apps.messaging.services import visible_messages
from apps.obligations.models import Obligation
from apps.obligations.services import instructions
from apps.publishing.models import Version
from apps.updates.models import UpdateItem
from tests.support import world
from tests.support.acts import flags, page, post, send, set_rights
from tests.support.ceremony import JSON, link_parts
from tests.support.content import report, stored, wav
from tests.support.defects import given
from tests.support.routes import PERSON_ROUTES, SERVICE_ROUTES, fill, handler_spy, method, service_token, view


def seen(cast, who):
    """The messages `who` gets from the poll the Messages page makes."""
    response = cast.client(who).get(cast.page(cast.A, "api/messages/"), headers=JSON)
    assert response.status_code == 200, response.content
    return {item["id"] for item in response.json()["messages"]}


def ask(cast, approver, by="admin", document=None, **fields):
    """An approval request, made the way the office page makes it."""
    data = {
        "approver": cast.people[approver].pk,
        "kind": "internal",
        "title": "SYNTHETIC approval",
        "description": "SYNTHETIC details",
        **fields,
    }
    if document is not None:
        data["document_id"] = str(document.id)
    response = post(cast, by, "approvals/create/", data)
    assert response.status_code == 201, response.content
    return response.json()["id"]


def decide(cast, who, approval, decision="approved", version=1, comment="", digest=""):
    return post(
        cast,
        who,
        f"approvals/{approval}/decide/",
        {"decision": decision, "version": version, "comment": comment, "digest": digest},
    )


def approval(cast, approval_id):
    with tenant_context(cast.A.id):
        return Approval.objects.get(id=approval_id)


def obligation(cast, text="SYNTHETIC: send the September payroll file", title="SYNTHETIC payroll file"):
    due = (timezone.now() + timedelta(days=7)).isoformat()
    response = post(
        cast, "admin", "office/obligations/create/", {"title": title, "action_text": text, "due_at": due}
    )
    assert response.status_code == 201, response.content
    return response.json()["id"]


def act(cast, who, item, action, note="", revision=None):
    """An action from the obligation's page, which names the revision it shows (by default the current one)."""
    revision = current(cast, item).revision if revision is None else revision
    return post(
        cast, who, f"obligations/{item}/action/", {"action": action, "note": note, "revision": revision}
    )


def current(cast, item):
    with tenant_context(cast.A.id):
        return Obligation.objects.get(id=item)


def alert(cast, kind, subject_kind, subject_id, detail=""):
    with tenant_context(cast.A.id):
        lock_audit_chain()
        return raise_alert(kind, subject_kind, subject_id, detail)


# RIGHTS-02: message audiences, applied before a page is cut -----------------------------------------------------


def test_a_helper_reads_their_own_conversation_and_owners_read_the_whole_business(cast):
    owners = send(cast, "owner_a", "SYNTHETIC owner question")
    helpers = send(cast, "helper", "SYNTHETIC helper question")
    to_owner = send(cast, "admin", "SYNTHETIC answer to the owner", reply_to=owners)
    to_helper = send(cast, "admin", "SYNTHETIC answer to the helper", reply_to=helpers)
    to_all = send(cast, "admin", "SYNTHETIC notice to the business")
    everything = {owners, helpers, to_owner, to_helper, to_all}
    assert seen(cast, "helper") == {helpers, to_helper}
    for label in ("owner_a", "rep", "clerk", "admin"):
        assert seen(cast, label) == everything, label


def test_with_separate_conversations_each_owner_and_representative_reads_their_own(cast):
    """The owner may give each person their own conversation with the office. Then owners and
    representatives read what they sent, what answers them and the office's messages to the whole business; the
    office reads everything; a reply's notice reaches only the person it answers; and the owner chooses, not others."""
    from apps.businesses.models import BusinessSettings
    from apps.notifications.models import Notification

    refused = cast.client("rep").post(
        cast.page(cast.A, "people/conversations/"), {"separate": "true"}, headers=JSON
    )
    assert refused.status_code == 403
    chosen = cast.client("owner_a").post(
        cast.page(cast.A, "people/conversations/"), {"separate": ["false", "true"]}, headers=JSON
    )
    assert chosen.status_code == 200 and chosen.json()["separate"] is True, chosen.content
    owners = send(cast, "owner_a", "SYNTHETIC owner question")
    reps = send(cast, "rep", "SYNTHETIC representative question")
    helpers = send(cast, "helper", "SYNTHETIC helper question")
    to_owner = send(cast, "admin", "SYNTHETIC answer to the owner", reply_to=owners)
    to_rep = send(cast, "admin", "SYNTHETIC answer to the representative", reply_to=reps)
    to_all = send(cast, "admin", "SYNTHETIC notice to the business")
    assert seen(cast, "owner_a") == {owners, to_owner, to_all}
    assert seen(cast, "rep") == {reps, to_rep, to_all}
    assert seen(cast, "helper") == {helpers}
    assert seen(cast, "admin") == {owners, reps, helpers, to_owner, to_rep, to_all}
    with tenant_context(cast.A.id):
        told = set(
            Notification.objects.filter(event_key__startswith=f"reply:{to_owner}").values_list(
                "recipient_id", flat=True
            )
        )
    assert cast.owner_a.pk in told and cast.people["rep"].pk not in told
    assert (
        b"SYNTHETIC answer to the owner" not in cast.client("rep").get(cast.page(cast.A, "messages/")).content
    )
    from apps.businesses.models import Membership
    from apps.messaging.services import is_visible

    with tenant_context(cast.A.id):  # a file sent from «Έγγραφα» stays the business's, the conversation apart
        rep = Membership.objects.get(person=cast.people["rep"])
        upload = Message(
            direction="in", sender=cast.owner_a, audience_person=cast.owner_a, audience_rights=["documents"]
        )
        assert is_visible(rep, cast.people["rep"], upload)
    cast.client("owner_a").post(
        cast.page(cast.A, "people/conversations/"), {"separate": "false"}, headers=JSON
    )
    assert seen(cast, "rep") == {owners, reps, helpers, to_owner, to_rep, to_all}
    with tenant_context(cast.A.id):
        assert not BusinessSettings.objects.get().separate_conversations


def test_an_open_conversation_is_told_when_the_rule_it_was_drawn_under_changed(cast):
    """A representative's tab left open kept the owner's messages, and their files'
    names, after the owner chose separate conversations. The page and its feed carry a mark of what the reader may
    read; the feed says whether it holds everything; an older page, which has no feed, asks for the mark alone."""
    owners = send(cast, "owner_a", "SYNTHETIC owner question")
    reps = send(cast, "rep", "SYNTHETIC representative question")
    client = cast.client("rep")
    page = client.get(cast.page(cast.A, "messages/")).content.decode()
    mark = page.split('data-view="')[1].split('"')[0]
    assert mark and f'id="message-{owners}"' in page and 'data-at="20' in page
    feed = client.get(cast.page(cast.A, "api/messages/"), headers=JSON).json()
    assert feed["view"] == mark and feed["older"] is False
    assert {m["id"] for m in feed["messages"]} == {owners, reps}
    same = client.get(cast.page(cast.A, "api/messages/"), {"state": feed["state"]}, headers=JSON).json()
    assert same == {"state": feed["state"], "view": mark, "unchanged": True}
    assert client.get(cast.page(cast.A, "api/messages/"), {"peek": "1"}, headers=JSON).json() == {
        "view": mark
    }
    cast.client("owner_a").post(
        cast.page(cast.A, "people/conversations/"), {"separate": "true"}, headers=JSON
    )
    after = client.get(cast.page(cast.A, "api/messages/"), {"state": feed["state"]}, headers=JSON).json()
    assert not after.get("unchanged") and after["view"] != mark and after["older"] is False
    assert [m["id"] for m in after["messages"]] == [reps]
    peek = client.get(cast.page(cast.A, "api/messages/"), {"peek": "1"}, headers=JSON).json()
    assert peek == {"view": after["view"]}
    # The owner's own set changed too (the representative's question left it), and their mark with it.
    owner = cast.client("owner_a").get(cast.page(cast.A, "messages/")).content.decode()
    assert f'id="message-{reps}"' not in owner and f'id="message-{owners}"' in owner


def test_a_payroll_question_and_its_answer_reach_only_people_with_payroll(cast):
    question = send(cast, "owner_a", "SYNTHETIC-PAYROLL-QUESTION", required_right="payroll")
    answer = send(cast, "admin", "SYNTHETIC payroll answer", reply_to=question)
    assert {question, answer} <= seen(cast, "owner_a") and {question, answer} <= seen(cast, "admin")
    for label in ("rep", "clerk", "helper"):
        assert not {question, answer} & seen(cast, label), label
    assert b"SYNTHETIC-PAYROLL-QUESTION" not in page(cast, "clerk", "office/inbox/").content
    assert b"SYNTHETIC-PAYROLL-QUESTION" in page(cast, "admin", "office/inbox/").content


def test_an_ai_draft_drawn_from_a_payroll_report_is_shown_only_to_staff_with_payroll(cast):
    """The question is plain, but the draft may quote the report it drew on: the inbox shows it only to staff who may
    open every file behind it (RIGHTS-03)."""
    from core.runtime import encrypt_text
    from apps.messaging.models import DraftReply

    question = send(cast, "owner_a", "SYNTHETIC question about salaries")
    salaries = report(cast.A, right="payroll")
    with tenant_context(cast.A.id):
        draft = DraftReply(
            message_id=question,
            source_snapshot={
                str(salaries.document_id): salaries.document.sha256,
                f"version:{salaries.id}": salaries.number,
            },
        )
        draft.business_id = cast.A.id
        draft.body_enc = encrypt_text("SYNTHETIC-PAYROLL-DRAFT", "draft", cast.A.id, draft.id)
        draft.save()
    assert b"SYNTHETIC question about salaries" in page(cast, "clerk", "office/inbox/").content
    assert b"SYNTHETIC-PAYROLL-DRAFT" not in page(cast, "clerk", "office/inbox/").content
    assert b"SYNTHETIC-PAYROLL-DRAFT" in page(cast, "admin", "office/inbox/").content


def test_a_file_sent_in_a_payroll_message_is_as_private_as_the_message(cast):
    sheet = stored(cast.A, "salaries.txt", right="documents", uploaded_by=cast.owner_a)
    send(cast, "owner_a", "SYNTHETIC salaries attached", document_id=str(sheet.id), required_right="payroll")
    for label in ("rep", "clerk"):
        assert page(cast, label, f"documents/{sheet.id}/view/").status_code == 404, label
    assert page(cast, "admin", f"documents/{sheet.id}/view/").status_code == 200


def test_a_file_sent_again_in_a_new_message_keeps_the_restrictions_it_travelled_with(cast):
    sheet = stored(cast.A, "salaries.txt", right="documents", uploaded_by=cast.owner_a)
    send(cast, "owner_a", "SYNTHETIC salaries attached", document_id=str(sheet.id), required_right="payroll")
    again = send(cast, "owner_a", "SYNTHETIC the same file again", document_id=str(sheet.id))
    assert again not in seen(cast, "rep") and again in seen(cast, "admin")
    assert page(cast, "rep", f"documents/{sheet.id}/view/").status_code == 404


def test_a_colleague_who_reads_a_message_opens_the_file_it_carries(cast):
    """A file one of the client's people sent in a message opened only for its sender, though a colleague who
    reads the whole conversation was shown it there. Whoever may read the message opens its file; nobody else does."""
    invoice = stored(cast.A, "invoice.txt", source="client", right="documents", uploaded_by=cast.rep)
    send(cast, "rep", "SYNTHETIC invoice attached", document_id=str(invoice.id))
    assert page(cast, "owner_a", f"documents/{invoice.id}/view/").status_code == 200
    assert (
        page(cast, "helper", f"documents/{invoice.id}/view/").status_code == 404
    )  # reads only their own messages
    sheet = stored(cast.A, "salaries.txt", source="client", right="documents", uploaded_by=cast.owner_a)
    send(cast, "owner_a", "SYNTHETIC salaries attached", document_id=str(sheet.id), required_right="payroll")
    assert page(cast, "rep", f"documents/{sheet.id}/view/").status_code == 404  # no payroll right
    set_rights(cast, "rep", world.ALL)
    assert page(cast, "rep", f"documents/{sheet.id}/view/").status_code == 200


def test_a_narration_sent_in_a_new_message_keeps_the_restrictions_of_its_report(cast):
    version = report(cast.A)
    voice = stored(cast.A, "narration.wav", wav(), source="worker", published=True, right="reports")
    with tenant_context(cast.A.id):
        Version.objects.filter(id=version.id).update(audio=voice)
    # The office sends what it published.
    send(
        cast,
        "admin",
        "SYNTHETIC report for payroll",
        document_id=str(version.document_id),
        required_right="payroll",
    )
    again = send(cast, "admin", "SYNTHETIC its narration", document_id=str(voice.id))
    assert again not in seen(cast, "rep") and again in seen(cast, "admin")


def test_only_staff_who_may_read_a_report_withdraw_it_or_approve_its_media(cast):
    """By its id, a member of staff without payroll withdrew a report a payroll message carries, or approved
    its narration."""
    version = report(cast.A)
    send(
        cast,
        "admin",
        "SYNTHETIC report for payroll",
        document_id=str(version.document_id),
        required_right="payroll",
    )
    media = stored(cast.A, "narration.wav", wav(), source="worker", published=False, right="reports")
    with tenant_context(cast.A.id):
        job = AIJob.objects.create(
            kind="narrate",
            subject_kind="version",
            subject_id=version.id,
            status="review",
            output_document=media,
        )
    withdraw = f"office/versions/{version.id}/withdraw/"
    assert post(cast, "clerk", f"office/jobs/{job.id}/approve-media/").status_code == 404
    assert post(cast, "clerk", withdraw, {"note": "SYNTHETIC: the wrong month"}).status_code == 404
    with tenant_context(cast.A.id):
        assert (
            Version.objects.get(id=version.id).status == "published"
            and AIJob.objects.get(id=job.id).status == "review"
        )
    assert post(cast, "admin", f"office/jobs/{job.id}/approve-media/").status_code == 200
    assert post(cast, "admin", withdraw, {"note": "SYNTHETIC: the wrong month"}).status_code == 200


def test_only_staff_who_may_read_a_report_ask_for_its_narration(cast):
    """The one asking set the version's script for good (another script needs a new version) without being able
    to read the report; only the one approving was checked."""
    version = report(cast.A)
    send(
        cast,
        "admin",
        "SYNTHETIC report for payroll",
        document_id=str(version.document_id),
        required_right="payroll",
    )
    path, script = f"office/versions/{version.id}/media/", "SYNTHETIC: the quarter in one minute."
    assert post(cast, "clerk", path, {"kind": "narrate", "script": script}).status_code == 404
    with tenant_context(cast.A.id):
        assert Version.objects.get(id=version.id).script_enc == version.script_enc
        assert not AIJob.objects.filter(kind="narrate").exists()
    assert post(cast, "admin", path, {"kind": "narrate", "script": script}).status_code == 201


def test_a_withdrawal_notice_opens_for_everyone_it_reaches(cast):
    """It pointed at Documents, which someone with reports alone cannot open."""
    from apps.notifications.models import Notification

    set_rights(cast, "rep", ["messages", "reports"])
    version = report(cast.A)
    assert (
        post(
            cast, "admin", f"office/versions/{version.id}/withdraw/", {"note": "SYNTHETIC: the wrong month"}
        ).status_code
        == 200
    )
    with tenant_context(cast.A.id):
        told = list(Notification.objects.filter(event_key=f"withdrawn:{version.id}"))
    assert {notice.recipient_id for notice in told} == {cast.owner_a.pk, cast.rep.pk}
    for notice in told:
        who = "rep" if notice.recipient_id == cast.rep.pk else "owner_a"
        assert cast.client(who).get(notice.path).status_code == 200, (who, notice.path)


def test_hidden_messages_never_crowd_visible_ones_off_a_page(cast):
    plain = send(cast, "owner_a", "SYNTHETIC plain question")
    for n in range(3):
        send(cast, "owner_a", f"SYNTHETIC payroll question {n}", required_right="payroll")
    with tenant_context(cast.A.id, cast.rep.pk):
        assert [item["id"] for item in visible_messages(cast.rep, limit=1)] == [plain]


def test_messages_saved_in_the_same_instant_are_both_paged(cast):
    first = send(cast, "owner_a", "SYNTHETIC first")
    second = send(cast, "owner_a", "SYNTHETIC second")
    with tenant_context(cast.A.id):
        Message.objects.filter(id__in=[first, second]).update(created_at=timezone.now())
    with tenant_context(cast.A.id, cast.owner_a.pk):
        newest = visible_messages(cast.owner_a, limit=1)[0]["id"]
        older = [item["id"] for item in visible_messages(cast.owner_a, before=newest, limit=1)]
    assert {newest, *older} == {first, second}


def test_a_page_asks_to_mark_read_only_what_was_sent_to_its_reader_and_is_unread(cast):
    """Each read mark is a write under the business lock: the page asks only for messages from the other side that
    this side has not read (conv-10: every message that scrolled into view was marked, its reader's own too)."""
    question = send(cast, "owner_a", "SYNTHETIC question")
    answer = send(cast, "admin", "SYNTHETIC answer", reply_to=question)

    def unread(who):
        html = page(cast, who, "messages/").content.decode()
        return set(re.findall(r'data-message-id="([^"]+)"[^>]*data-unread', html))

    assert unread("owner_a") == {answer} and unread("admin") == {question}
    assert post(cast, "owner_a", f"messages/{answer}/read/").status_code == 200
    assert unread("owner_a") == set() and unread("admin") == {question}


def test_internal_notes_are_written_by_the_office_and_never_shown_to_the_client(cast):
    question = send(cast, "owner_a", "SYNTHETIC question")
    assert (
        post(cast, "owner_a", f"office/messages/{question}/note/", {"body": "SYNTHETIC"}).status_code == 403
    )
    sneaked = post(cast, "owner_a", "messages/send/", {"body": "SYNTHETIC sneaked", "internal": True})
    assert sneaked.status_code == 403 and sneaked.json()["error"] == "use_internal_note_endpoint"
    noted = post(cast, "admin", f"office/messages/{question}/note/", {"body": "SYNTHETIC-INTERNAL-NOTE"})
    assert noted.status_code == 201
    with tenant_context(cast.A.id):
        assert InternalNote.objects.count() == 1 and Message.objects.count() == 1
    for label in ("owner_a", "rep", "helper"):
        assert b"SYNTHETIC-INTERNAL-NOTE" not in page(cast, label, "messages/").content
        assert (
            b"SYNTHETIC-INTERNAL-NOTE"
            not in cast.client(label).get(cast.page(cast.A, "api/messages/")).content
        )


# RIGHTS-01: an alert opens only for staff who may open its subject ----------------------------------------------


def test_an_alert_about_a_payroll_file_is_hidden_from_staff_without_payroll(cast):
    payroll = stored(cast.A, "payroll.txt", right="payroll", scan_state="quarantined")
    raised = alert(cast, "scan_unavailable", "document", payroll.id, "scan_pending")
    act_path = f"office/alerts/{raised.id}/act/"
    assert act_path not in page(cast, "clerk", "office/alerts/").content.decode()
    assert (
        post(cast, "clerk", act_path, {"action": "resolve", "note": "SYNTHETIC checked"}).status_code == 404
    )
    assert act_path in page(cast, "admin", "office/alerts/").content.decode()
    assert (
        post(cast, "admin", act_path, {"action": "resolve", "note": "SYNTHETIC checked"}).status_code == 200
    )


# RIGHTS-04: approvals follow the file they are about ------------------------------------------------------------


def test_an_approval_goes_only_to_someone_who_holds_approvals_and_may_open_its_file(cast):
    payroll = stored(cast.A, "payroll.txt", right="payroll", published=True)
    refused = post(
        cast,
        "admin",
        "approvals/create/",
        {"approver": cast.rep.pk, "kind": "internal", "title": "SYNTHETIC", "document_id": str(payroll.id)},
    )
    assert refused.status_code == 403 and refused.json()["error"] == "approver_file_right_required"
    no_right = post(
        cast,
        "admin",
        "approvals/create/",
        {"approver": cast.helper.pk, "kind": "internal", "title": "SYNTHETIC"},
    )
    assert no_right.status_code == 400 and no_right.json()["error"] == "invalid_approver"
    with tenant_context(cast.A.id):
        assert not Approval.objects.exists()


def test_only_a_clients_own_upload_is_asked_about_before_it_is_published(cast):
    draft = stored(cast.A, "draft-return.txt", source="staff", right="documents", published=False)
    refused = post(
        cast,
        "admin",
        "approvals/create/",
        {"approver": cast.owner_a.pk, "kind": "internal", "title": "SYNTHETIC", "document_id": str(draft.id)},
    )
    assert refused.status_code == 409 and refused.json()["error"] == "publish_office_document_first"
    with tenant_context(cast.A.id):  # a request left from before the rule
        Approval.objects.create(
            kind="internal", title="SYNTHETIC", requested_by=cast.admin, approver=cast.owner_a, document=draft
        )
    assert (
        cast.client("owner_a")
        .get(cast.page(cast.A, f"documents/{draft.id}/download/"), headers=JSON)
        .status_code
        == 404
    )
    upload = stored(cast.A, "invoice.txt", right="documents", uploaded_by=cast.rep)
    ask(cast, "owner_a", by="rep", document=upload)
    assert (
        cast.client("owner_a")
        .get(cast.page(cast.A, f"documents/{upload.id}/download/"), headers=JSON)
        .status_code
        == 200
    )


def test_an_approver_who_loses_the_files_right_neither_sees_nor_decides_it_and_it_is_cancelled(cast):
    statement = stored(cast.A, "statement.txt", right="reports", published=True)
    asked = ask(cast, "rep", document=statement)
    assert [str(item.id) for item in page(cast, "rep", "business/").context["approvals"]] == [asked]
    changed = post(
        cast,
        "owner_a",
        f"people/{cast.members[('rep', 'A')].id}/rights/",
        {"rights": sorted(set(world.NO_PAYROLL) - {"reports"})},
    )
    assert changed.status_code == 200, changed.content
    assert list(page(cast, "rep", "business/").context["approvals"]) == []
    assert decide(cast, "rep", asked).status_code == 403
    with tenant_context(cast.A.id):
        lock_audit_chain()
        from apps.obligations.services import reminders

        reminders()
    assert approval(cast, asked).decision == "cancelled"


def test_an_approval_about_a_withdrawn_file_cannot_be_approved(cast):
    statement = stored(cast.A, "statement.txt", right="documents", published=True)
    asked = ask(cast, "owner_a", document=statement)
    with tenant_context(cast.A.id):
        Document.objects.filter(id=statement.id).update(withdrawn=True)
    assert decide(cast, "owner_a", asked).status_code == 409
    assert approval(cast, asked).decision == "pending"


def test_an_approval_about_a_purged_file_cannot_be_decided(cast):
    statement = stored(cast.A, "statement.txt", right="documents", published=True)
    asked = ask(cast, "owner_a", document=statement)
    with tenant_context(cast.A.id):
        Document.objects.filter(id=statement.id).update(purged_at=timezone.now())
    response = decide(cast, "owner_a", asked)
    assert response.status_code in (409, 410) and approval(cast, asked).decision == "pending"


FILING = {
    "kind": "office_prepared",
    "title": "SYNTHETIC δήλωση ΦΠΑ",
    "authority": "taxisnet",
    "period": "2026-09",
}


def published_return(cast, jobs, monkeypatch):
    """`publish(amount)`: one more version of the same synthetic return, published; the submission."""
    from tests.support.content import Office

    office = Office(cast, jobs, monkeypatch, auto=True)

    def publish(amount):
        raw = f"AFM {cast.A.afm} period 2026-09 SYNTHETIC ΦΠΑ {amount}".encode()
        sent = office.through(raw, source_ref="synthetic-return", title="SYNTHETIC δήλωση ΦΠΑ 09/2026")
        assert sent.status == "published", sent.script_checks
        return sent

    return publish


def test_an_approval_is_of_the_report_version_asked_about_and_ends_when_another_replaces_it(
    cast, jobs, monkeypatch
):
    """The office corrected a return while the client's «Συμφωνώ» to it was still asked.
    A freshly loaded page offered the first version for authorisation, the client agreed to it, and the office read
    «Εγκρίθηκε» with nothing saying which version. The request is of the version it was asked for: both pages name
    it, it ends when another version takes its place, and the office asks for the new one itself."""
    from apps.audit.models import AuditEvent
    from apps.notifications.models import Notification

    publish = published_return(cast, jobs, monkeypatch)
    first = publish(1000)
    asked = ask(cast, "owner_a", document=first.document, **FILING)
    item = approval(cast, asked)
    assert item.report_id == first.version_id
    press = f"approvals/{asked}/decide/"
    shown = page(cast, "owner_a", "business/").content.decode()
    assert press in shown and "Αφορά την έκδοση 1 της αναφοράς." in shown
    assert "έκδοση 1 της αναφοράς" in page(cast, "admin", "office/approvals/").content.decode()

    second = publish(2000)
    assert approval(cast, asked).decision == "cancelled"
    fresh = page(cast, "owner_a", "business/").content.decode()
    assert press not in fresh and "Η αναφορά αντικαταστάθηκε από νεότερη έκδοση" in fresh
    # The tab that was open before the correction still holds the button and the right words.
    old_tab = decide(cast, "owner_a", asked, digest=item.authorisation_digest)
    assert old_tab.status_code == 409 and approval(cast, asked).decision == "cancelled"
    assert page(cast, "owner_a", "").context["calendar"] is not None  # the first page opens without it
    desk = page(cast, "admin", "office/approvals/").content.decode()
    assert "ζητήστε ξανά έγκριση για τη νέα έκδοση" in desk
    with tenant_context(cast.A.id):
        ended = AuditEvent.objects.filter(event="approval.cancelled", object_id=asked).get()
        assert ended.metadata["reason"] == "report_replaced"
        assert Notification.objects.filter(
            recipient=cast.admin, event_key=f"approval-ended:{second.version_id}"
        ).exists()
        assert not AuditEvent.objects.filter(event="approval.approved").exists()

    # No consent carries over and the first version is never asked about again: the office asks for the new one.
    again = post(
        cast,
        "admin",
        "approvals/create/",
        {"approver": cast.owner_a.pk, "document_id": str(first.document_id), **FILING},
    )
    assert (again.status_code, again.json()["error"]) == (409, "approval_report_replaced")
    renewed = ask(cast, "owner_a", document=second.document, **FILING)
    assert approval(cast, renewed).report_id == second.version_id
    assert "Αφορά την έκδοση 2 της αναφοράς." in page(cast, "owner_a", "business/").content.decode()
    agreed = decide(cast, "owner_a", renewed, digest=approval(cast, renewed).authorisation_digest)
    assert agreed.status_code == 200 and approval(cast, renewed).decision == "approved"
    with tenant_context(cast.A.id):
        said = AuditEvent.objects.filter(event="approval.approved", object_id=renewed).get()
        assert (said.metadata["report"], said.metadata["report_version"]) == (str(second.version_id), 2)


def test_a_replaced_report_is_never_approved_and_what_was_answered_or_is_about_no_report_stays(
    cast, jobs, monkeypatch
):
    """F5's other cases. A request from before requests kept their version (no `report`), or one that for any reason
    still waits on a replaced version, is refused at the answer by the file it names. What the client answered before
    the correction stays as answered, and a request about no report is untouched by a publication."""
    publish = published_return(cast, jobs, monkeypatch)
    first = publish(1000)
    answered = ask(cast, "owner_a", document=first.document, **FILING)
    assert (
        decide(cast, "owner_a", answered, digest=approval(cast, answered).authorisation_digest).status_code
        == 200
    )
    older = ask(cast, "owner_a", document=first.document, **FILING)
    waiting = ask(cast, "owner_a", document=first.document, **FILING)
    plain = ask(cast, "owner_a")  # about no file
    upload = stored(cast.A, "statement.txt", right="documents", published=True)
    own = ask(cast, "owner_a", document=upload)  # about a file that is no report
    with tenant_context(cast.A.id):
        Approval.objects.filter(id=older).update(report=None)  # as one asked before reports were named
    publish(2000)
    assert [approval(cast, each).decision for each in (answered, older, waiting, plain, own)] == [
        "approved",
        "cancelled",
        "cancelled",
        "pending",
        "pending",
    ]
    with tenant_context(cast.A.id):  # as if the publication had not ended them
        Approval.objects.filter(id__in=[older, waiting]).update(decision="pending", decided_at=None)
    for each in (older, waiting):
        for answer in ("approved", "rejected"):
            refused = decide(cast, "owner_a", each, answer, digest=approval(cast, each).authorisation_digest)
            assert (refused.status_code, refused.json()["error"]) == (409, "approval_report_replaced")
        assert approval(cast, each).decision == "pending"
    shown = page(cast, "owner_a", "business/").content.decode()
    assert f"approvals/{older}/decide/" not in shown and f"approvals/{waiting}/decide/" not in shown
    assert f"approvals/{plain}/decide/" in shown and f"approvals/{own}/decide/" in shown
    assert (
        decide(cast, "owner_a", plain).status_code == 200 and decide(cast, "owner_a", own).status_code == 200
    )


def test_an_approval_from_before_the_upgrade_ends_before_any_reminder_once_its_report_was_replaced(
    cast, jobs, monkeypatch
):
    """An approval asked under the version before (no report version kept with it)
    whose report was replaced before the upgrade stayed pending after it: the client could not answer it, yet the
    sweep reminded them of it and its notices stayed to be sent. The upgrade binds each such approval to the version
    its file was published as (approvals 0006); its notices then go no more, and the sweep ends it before its
    reminders, with the office told. One about a report still current is bound and left to be answered."""
    from importlib import import_module
    from django.db import connection
    from apps.approvals import services as approvals
    from apps.audit.models import AuditEvent
    from apps.notifications.models import Notification
    from apps.notifications.services import should_cancel
    from apps.obligations.services import reminders
    from tests.support.content import Office

    publish = published_return(cast, jobs, monkeypatch)
    first = publish(1000)
    asked = ask(cast, "owner_a", document=first.document, **FILING)
    # Another report, still current after the upgrade.
    office = Office(cast, jobs, monkeypatch, auto=True)
    other = office.through(
        f"AFM {cast.A.afm} period 2026-10 SYNTHETIC ΦΠΑ 500".encode(),
        source_ref="synthetic-return-october",
        title="SYNTHETIC δήλωση ΦΠΑ 10/2026",
    )
    assert other.status == "published", other.script_checks
    current = ask(cast, "owner_a", document=other.document, **{**FILING, "period": "2026-10"})
    with tenant_context(cast.A.id):
        Approval.objects.filter(id__in=[asked, current]).update(report=None)  # as asked before the upgrade
    with monkeypatch.context() as before:
        before.setattr(
            approvals, "retire_replaced", lambda deliverable=None: []
        )  # that version ended nothing
        second = publish(2000)
    assert approval(cast, asked).decision == "pending"

    migration = import_module("apps.approvals.migrations.0006_bind_reports")
    with tenant_context(cast.A.id), connection.cursor() as cursor:
        migration.bind_client(cursor, cast.A.id)  # one client's pass, as the migration runs it for each
    assert (approval(cast, asked).report_id, approval(cast, asked).decision) == (first.version_id, "pending")
    assert (approval(cast, current).report_id, approval(cast, current).decision) == (
        other.version_id,
        "pending",
    )
    # Before any sweep: the notices of the replaced one go no more, and its answer is refused; the other's stand.
    with tenant_context(cast.A.id):
        stale = list(Notification.objects.filter(event_key__startswith=f"approval:{asked}:"))
        assert stale and all(should_cancel(n) for n in stale)
        live = list(Notification.objects.filter(event_key__startswith=f"approval:{current}:"))
        assert live and not any(should_cancel(n) for n in live)
    refused = decide(cast, "owner_a", asked, digest=approval(cast, asked).authorisation_digest)
    assert (refused.status_code, refused.json()["error"]) == (409, "approval_report_replaced")
    # The sweep, with both reminders due: the replaced one ends, the office is told, and only the other is reminded.
    with tenant_context(cast.A.id):
        lock_audit_chain()
        Approval.objects.filter(id__in=[asked, current]).update(
            next_reminder_at=timezone.now() - timedelta(minutes=1)
        )
        known = set(Notification.objects.values_list("id", flat=True))
        assert reminders() == 1
        made = Notification.objects.exclude(id__in=known)
        assert {n.event_key.split(":")[1] for n in made.filter(event_key__startswith="approval:")} == {
            current
        }
        ended = AuditEvent.objects.filter(event="approval.cancelled", object_id=asked).get()
        assert ended.metadata["reason"] == "report_replaced"
        assert Notification.objects.filter(
            recipient=cast.admin, event_key=f"approval-ended:{second.version_id}"
        ).exists()
        assert reminders() == 0  # and nothing more on the next sweep
    assert (approval(cast, asked).decision, approval(cast, current).decision) == ("cancelled", "pending")
    agreed = decide(cast, "owner_a", current, digest=approval(cast, current).authorisation_digest)
    assert agreed.status_code == 200 and approval(cast, current).decision == "approved"


def test_the_same_approval_form_again_is_told_how_its_request_stands_now(cast, jobs, monkeypatch):
    """The form sent again after a lost answer was answered with the request it had
    made, and told «στάλθηκε για έγκριση» also when that request had ended since."""
    publish = published_return(cast, jobs, monkeypatch)
    first = publish(1000)
    form = {
        "approver": cast.owner_a.pk,
        "document_id": str(first.document_id),
        "description": "SYNTHETIC details",
        "client_reference": "SYNTHETIC-form-approval-1",
        **FILING,
    }
    made = post(cast, "admin", "approvals/create/", form)
    assert made.status_code == 201 and made.json()["decision"] == "pending"
    again = post(cast, "admin", "approvals/create/", form)
    assert (again.status_code, again.json()["id"]) == (200, made.json()["id"])
    assert (
        again.json()["message"] == made.json()["message"]
        and "στάλθηκε για έγκριση" in again.json()["message"]
    )
    publish(2000)  # the report is replaced: the request ends
    ended = post(cast, "admin", "approvals/create/", form)
    assert (ended.status_code, ended.json()["id"], ended.json()["decision"]) == (
        200,
        made.json()["id"],
        "cancelled",
    )
    assert "στάλθηκε για έγκριση" not in ended.json()["message"]
    assert "η αναφορά του αντικαταστάθηκε από νεότερη έκδοση" in ended.json()["message"]
    with tenant_context(cast.A.id):
        assert Approval.objects.count() == 1  # still the one request
    # One the client answered says so.
    upload = stored(cast.A, "statement.txt", right="documents", published=True)
    plain = {
        "approver": cast.owner_a.pk,
        "kind": "internal",
        "title": "SYNTHETIC approval",
        "document_id": str(upload.id),
        "client_reference": "SYNTHETIC-form-approval-2",
    }
    asked = post(cast, "admin", "approvals/create/", plain).json()["id"]
    assert decide(cast, "owner_a", asked).status_code == 200
    answered = post(cast, "admin", "approvals/create/", plain)
    assert (answered.status_code, answered.json()["decision"]) == (200, "approved")
    assert answered.json()["message"] == "Το αίτημα αυτό είχε ήδη σταλεί και εγκρίθηκε."


def test_a_filing_authorisation_counts_only_for_the_words_the_client_was_shown(cast):
    filing = stored(cast.A, "vat-return.txt", right="documents", published=True)
    fields = {
        "kind": "office_prepared",
        "title": "SYNTHETIC VAT return",
        "authority": "taxisnet",
        "period": "2026-09",
    }
    by_office = post(
        cast,
        "admin",
        "approvals/create/",
        {"approver": cast.clerk.pk, "document_id": str(filing.id), **fields},
    )
    assert by_office.status_code == 403 and by_office.json()["error"] == "client_approver_required"
    asked = ask(cast, "owner_a", document=filing, **fields)
    assert decide(cast, "owner_a", asked, digest="0" * 64).status_code == 409
    assert (
        decide(cast, "owner_a", asked, digest=approval(cast, asked).authorisation_digest).status_code == 200
    )
    assert approval(cast, asked).decision == "approved"


def test_an_approval_comment_too_long_is_refused_whole_before_deciding(cast):
    asked = ask(cast, "owner_a")
    response = decide(cast, "owner_a", asked, "rejected", comment="SYNTHETIC reason " * 300)
    assert 400 <= response.status_code < 500 and approval(cast, asked).decision == "pending"


def test_the_office_reads_why_the_client_rejected_on_the_clients_page(cast):
    """End-to-end journey j05: the office's page for the client listed «Απορρίφθηκε» without the client's
    reason, which only «Η συνεργασία μας» showed. A request still waiting has no words to show."""
    rejected, waiting = ask(cast, "owner_a"), ask(cast, "owner_a", title="SYNTHETIC still waiting")
    assert decide(cast, "owner_a", rejected, "rejected", comment="SYNTHETIC λάθος ποσό").status_code == 200
    office = page(cast, "admin", "office/approvals/").content.decode()
    assert "Ο πελάτης: SYNTHETIC λάθος ποσό" in office and office.count("Ο πελάτης: ") == 1, waiting


def test_a_decision_says_the_office_was_told_only_when_it_was(cast):
    """Every decision said «Το γραφείο ενημερώθηκε.», also one the client's own people asked of each other,
    which the office does not follow and is not told of."""
    from apps.notifications.models import Notification

    def told(item):
        with tenant_context(cast.A.id):
            return Notification.objects.filter(event_key__startswith=f"approval-decided:{item}").exists()

    by_office = ask(cast, "owner_a")
    answered = decide(cast, "owner_a", by_office)
    assert answered.status_code == 200, answered.content
    assert answered.json()["message"] == "Η απόφασή σας καταγράφηκε. Το γραφείο ενημερώθηκε." and told(
        by_office
    )
    upload = stored(cast.A, "invoice.txt", right="documents", uploaded_by=cast.rep)
    between = ask(cast, "owner_a", by="rep", document=upload)
    answered = decide(cast, "owner_a", between)
    assert answered.status_code == 200, answered.content
    assert answered.json()["message"] == "Η απόφασή σας καταγράφηκε." and not told(between)
    # An office request nobody at the office may read any more (no one keeps «Εγκρίσεις») tells no one: nor does the
    # assistant keeping it, which reads no notices.
    from apps.businesses.models import Membership
    from tests.rules.test_office_api import key

    unread = ask(cast, "owner_a")
    key(cast)
    with tenant_context(cast.A.id):
        for member in Membership.objects.filter(role__in=["staff", "admin"]).select_related("person"):
            member.rights = (
                sorted({*member.rights, "approvals"})
                if member.person.agent
                else [right for right in member.rights if right != "approvals"]
            )
            member.save(update_fields=["rights"])
    answered = decide(cast, "owner_a", unread)
    assert answered.status_code == 200, answered.content
    assert answered.json()["message"] == "Η απόφασή σας καταγράφηκε." and not told(unread)


# RIGHTS-05: a decision is the client's word, given once ---------------------------------------------------------


def test_only_the_client_confirms_a_decision_and_only_once(cast):
    created = post(
        cast, "admin", "office/decisions/", {"title": "SYNTHETIC proposal", "proposal": "SYNTHETIC text"}
    )
    assert created.status_code == 201, created.content
    confirm = f"decisions/{created.json()['id']}/confirm/"
    office = post(cast, "admin", confirm, {"version": 1})
    assert office.status_code == 403 and office.json()["error"] == "decision_client_only"
    assert post(cast, "helper", confirm, {"version": 1}).status_code == 404
    assert post(cast, "owner_a", confirm, {"version": 1}).status_code == 200
    assert post(cast, "rep", confirm, {"version": 1}).status_code == 409


# Obligations: the client acts, the office verifies --------------------------------------------------------------


def test_an_obligation_moves_only_by_its_rules(cast):
    item = obligation(cast)
    assert page(cast, "helper", f"obligations/{item}/").status_code == 404
    assert act(cast, "owner_a", item, "acknowledge").json()["status"] == "open"
    assert act(cast, "owner_a", item, "submit").json()["status"] == "received"
    assert act(cast, "owner_a", item, "complete", "SYNTHETIC done").status_code == 403
    assert act(cast, "clerk", item, "complete").json()["error"] == "verification_note_required"
    assert act(cast, "clerk", item, "complete", "SYNTHETIC file checked").json()["status"] == "complete"
    assert (
        act(cast, "admin", item, "reopen", "SYNTHETIC the March sheet is missing").json()["status"] == "open"
    )
    reopened = current(cast, item)
    with tenant_context(cast.A.id):
        shown = instructions(reopened)
    assert reopened.revision == 2 and shown.endswith("SYNTHETIC the March sheet is missing")


def test_a_deadline_made_by_mistake_is_cancelled_with_a_reason_and_never_verified(cast):
    """A wrong amount or code could only be stopped with «Επαληθεύτηκε», which told the client the office
    had seen it done."""
    item = obligation(cast, title="SYNTHETIC wrong payment")
    shown = current(cast, item).revision
    assert act(cast, "owner_a", item, "cancel", "SYNTHETIC").status_code == 403
    assert act(cast, "clerk", item, "cancel").json()["error"] == "verification_note_required"
    assert (
        act(cast, "clerk", item, "cancel", "SYNTHETIC wrong amount, see the new one").json()["status"]
        == "cancelled"
    )
    cancelled = current(cast, item)
    assert (cancelled.verified_at, cancelled.verified_by_id) == (None, None)
    with tenant_context(cast.A.id):
        assert instructions(cancelled).endswith("SYNTHETIC wrong amount, see the new one")
    assert act(cast, "owner_a", item, "submit", revision=shown).status_code == 409  # the page from before
    assert act(cast, "owner_a", item, "submit").status_code == 409  # and the page now: nothing to pay
    assert act(cast, "admin", item, "reopen", "SYNTHETIC").status_code == 409  # a correct one is made anew
    assert "SYNTHETIC wrong payment" not in page(cast, "owner_a", "").content.decode()
    assert 'value="submit"' not in page(cast, "owner_a", f"obligations/{item}/").content.decode()


def test_a_cancelled_deadline_lapses_for_no_one_and_its_cancellation_is_still_told(cast):
    """A deadline cancelled by mistake became the office's overdue work after its date, and an alert
    raised before the cancellation stayed open."""
    from apps.businesses.models import OfficeAlert
    from apps.businesses.services import scan_for_alerts
    from apps.notifications.models import Notification
    from apps.notifications.services import should_cancel

    item = obligation(cast, title="SYNTHETIC wrong payment")
    later = timezone.now() + timedelta(days=8)

    def overdue():
        return OfficeAlert.objects.filter(
            kind="obligation_overdue", subject_id=item, resolved_at__isnull=True
        )

    with tenant_context(cast.A.id):
        lock_audit_chain()
        scan_for_alerts(later)
        given(overdue().exists(), "an open deadline past its date is the office's to chase")
    assert act(cast, "clerk", item, "cancel", "SYNTHETIC wrong amount").json()["status"] == "cancelled"
    with tenant_context(cast.A.id):
        lock_audit_chain()
        scan_for_alerts(later + timedelta(days=1))
        assert not overdue().exists()
        assert not Notification.objects.filter(
            obligation_id=item, event_key__endswith=":lapsed", status="queued"
        ).exists()
        told = Notification.objects.filter(obligation_id=item, event_key__endswith=":cancelled")
        given(told.exists(), "the owners are told of the cancellation")
        assert not any(should_cancel(notice) for notice in told)


def test_the_activity_shows_a_deadline_cancelled_after_a_payment(cast):
    """The payment declared was in the month's activity and its cancellation was not."""
    from apps.audit.activity import events

    item = obligation(cast, title="SYNTHETIC wrong payment")
    assert act(cast, "owner_a", item, "submit").status_code == 200
    assert act(cast, "clerk", item, "cancel", "SYNTHETIC wrong amount").status_code == 200
    with tenant_context(cast.A.id):
        found, _ = events(timezone.now() - timedelta(hours=1), timezone.now() + timedelta(hours=1))
    assert {"obligation.submit", "obligation.cancel"} <= {event.event for event in found}


def test_paid_pressed_twice_is_said_once(cast):
    """«Πλήρωσα» pressed twice was taken twice: a second audit event, a new time, the office told again."""
    from apps.audit.models import AuditEvent
    from apps.notifications.models import Notification

    item = obligation(cast)
    assert act(cast, "owner_a", item, "submit").json()["status"] == "received"
    first = current(cast, item)
    with tenant_context(cast.A.id):
        notices = Notification.objects.count()
    again = act(cast, "owner_a", item, "submit")
    assert again.status_code == 200 and again.json()["status"] == "received", again.content
    with tenant_context(cast.A.id):
        assert AuditEvent.objects.filter(event="obligation.submit", object_id=str(item)).count() == 1
        assert Notification.objects.count() == notices
    assert current(cast, item).submitted_at == first.submitted_at


def test_a_finished_obligation_takes_no_client_step_and_is_not_finished_twice(cast):
    """Its page offered the client both steps (one moved the time they were told and told the office of nothing new),
    and the office could finish it again, overwriting who verified it and why. Reopening it is still the office's."""
    item = obligation(cast)
    act(cast, "owner_a", item, "submit")
    act(cast, "clerk", item, "complete", "SYNTHETIC file checked")
    done = current(cast, item)
    for who, action, note in (
        ("owner_a", "acknowledge", ""),
        ("owner_a", "submit", ""),
        ("admin", "complete", "SYNTHETIC"),
    ):
        refused = act(cast, who, item, action, note)
        assert (refused.status_code, refused.json()["error"]) == (409, "invalid_obligation_action"), (
            who,
            action,
        )
    after = current(cast, item)
    assert (after.acknowledged_at, after.verified_at, after.verified_by_id) == (
        None,
        done.verified_at,
        cast.clerk.pk,
    )
    client = page(cast, "owner_a", f"obligations/{item}/").content.decode()
    office = page(cast, "admin", f"obligations/{item}/").content.decode()
    assert 'value="acknowledge"' not in client and 'value="submit"' not in client and "/action/" not in client
    assert (
        'value="acknowledge"' not in office
        and 'value="complete"' not in office
        and 'value="reopen"' in office
    )


def test_an_obligation_page_shows_each_step_and_keeps_the_verification_note_for_the_office(cast):
    item = obligation(cast)
    act(cast, "owner_a", item, "acknowledge")
    act(cast, "owner_a", item, "submit")
    assert act(cast, "clerk", item, "complete", "SYNTHETIC protocol 4471").json()["status"] == "complete"
    client = page(cast, "owner_a", f"obligations/{item}/").content.decode()
    office = page(cast, "clerk", f"obligations/{item}/").content.decode()
    for step in ("Ενημερωθήκατε", "Στάλθηκαν τα στοιχεία", "Επαληθεύτηκε από το γραφείο"):
        assert step in client and step in office, step
    assert "SYNTHETIC protocol 4471" in office and "SYNTHETIC protocol 4471" not in client


def chips(html, marker):
    """Each item of a list, by its title, with the state its chip names: [(title, kind, words)]."""
    found = []
    for piece in html.split(marker)[1:]:
        title = re.search(r"<(?:h3|h4|strong)>([^<]+)</", piece)[1]
        found.append(
            (title, *re.search(r'<span class="chip (\w+)">.*?</svg>([^<]+)</span>', piece, re.S).groups())
        )
    return found


def test_the_calendar_puts_each_thing_on_its_day_and_says_whose_move_each_deadline_is(cast):
    """The first page's calendar. What is still open stands on its date, or on today once that passed or when it has
    none (an approval); every deadline not complete says its state in words as well as colour: overdue only while the
    move is the client's, the office's once the client sent it. What is complete is on no day."""
    due, late, sent, done = (
        obligation(cast, title=f"SYNTHETIC {name}") for name in ("due", "late", "sent", "done")
    )
    with tenant_context(cast.A.id):
        for item, days in ((late, 2), (sent, 1)):
            Obligation.objects.filter(id=item).update(due_at=timezone.now() - timedelta(days=days))
    act(cast, "owner_a", sent, "submit")
    act(cast, "owner_a", done, "submit")
    act(cast, "clerk", done, "complete", "SYNTHETIC checked")
    ask(cast, "owner_a")
    today = timezone.localdate()
    with tenant_context(cast.A.id):
        on = timezone.localtime(Obligation.objects.get(id=due).due_at).date()

    def panels(address=""):
        html = page(cast, "owner_a", address).content.decode()
        return html, {piece[:10]: piece for piece in html.split('data-day-panel="')[1:]}

    html, days = panels()
    # Today holds what is late (the client's move), the approval, and what the office now has. No day opens by
    # itself: the page shows the list of what is needed from the client.
    assert chips(days[f"{today:%Y-%m-%d}"], '<a class="card task-card"') == [
        ("SYNTHETIC late", "late", "Εκπρόθεσμο"),
        ("SYNTHETIC approval", "act", "Προς έγκριση"),
        ("SYNTHETIC sent", "wait", "Περιμένει το γραφείο"),
    ]
    assert f'class="cal-day todo late" href="?day={today:%Y-%m-%d}#calendar"' in html  # red: something to do
    assert f'data-day-panel="{today:%Y-%m-%d}" hidden>' in html and "SYNTHETIC done" not in html
    listed = html.split("<div data-day-list>")[1].split('<div class="cal-panels')[0]
    assert re.findall(r'<span class="pending-kind">([^<]+)</span><strong>([^<]+)', listed) == [
        ("Προθεσμία", "SYNTHETIC late"),
        ("Χρειάζεται την έγκρισή σας", "SYNTHETIC approval"),
        ("Προθεσμία", "SYNTHETIC due"),
    ]  # soonest first; what the office now holds («SYNTHETIC sent») is not asked of the client
    assert "Έληξε στις" in listed and f'Έως <span class="mono">{on:%d/%m/%Y}' in listed
    # The one still to come stands on its own date; its day, opened, shows it alone.
    html, days = panels(f"?day={on:%Y-%m-%d}")
    assert f'data-day-panel="{on:%Y-%m-%d}">' in html and "<div data-day-list hidden>" in html
    assert chips(days[f"{on:%Y-%m-%d}"], '<a class="card task-card"') == [
        ("SYNTHETIC due", "act", "Χρειάζεται ενέργεια")
    ]
    # A link to a day that holds nothing (any more) opens the month as it is, never an empty day.
    html, days = panels(f"?day={today - timedelta(days=40):%Y-%m-%d}")
    assert f'data-day-panel="{today:%Y-%m-%d}" hidden>' in html and "<div data-day-list>" in html
    finished = page(cast, "owner_a", f"obligations/{done}/").content.decode()
    assert '<span class="chip ok">' in finished and "Ολοκληρώθηκε</span>" in finished


def test_the_phone_tabs_lead_only_where_the_person_may_go(cast):
    def tabs(who):
        bar = re.search(r'<nav class="tabbar"[^>]*>(.*?)</nav>', page(cast, who, "").content.decode(), re.S)[
            1
        ]
        return re.findall(r'<a href="([^"]+)"[^>]*>.*?</svg>([^<]+)</a>', bar)

    full = tabs("owner_a")
    assert [label for _, label in full] == ["Σήμερα", "Φάκελος", "Μηνύματα", "Ημερολόγιο", "Περισσότερα"]
    assert [label for _, label in tabs("helper")] == ["Σήμερα", "Φάκελος", "Μηνύματα", "Περισσότερα"]
    set_rights(cast, "helper", ["messages"])
    assert [label for _, label in tabs("helper")] == ["Σήμερα", "Μηνύματα", "Περισσότερα"]
    for href, label in full[:-1]:
        assert cast.client("owner_a").get(href.split("#")[0]).status_code == 200, label
    assert full[-1][0] == "#menu" and full[3][0].endswith("/#calendar")


@pytest.mark.parametrize("body,error", [("x" * 30001, "note_too_long"), ("   ", "note_required")])
def test_an_internal_note_is_kept_whole_or_refused(cast, body, error):
    question = send(cast, "owner_a", "SYNTHETIC question")
    refused = post(cast, "admin", f"office/messages/{question}/note/", {"body": body})
    assert refused.status_code == 400 and refused.json()["error"] == error
    with tenant_context(cast.A.id):
        assert not InternalNote.objects.filter(message_id=question).exists()


def test_an_obligation_note_too_long_is_refused_whole(cast):
    item = obligation(cast)
    refused = act(cast, "clerk", item, "complete", "x" * 1001)
    assert refused.status_code == 400 and refused.json()["error"] == "note_too_long"
    assert current(cast, item).status == "open"


@pytest.mark.parametrize(
    "route,fields,error",
    [
        ("office/decisions/", {"title": "SYNTHETIC proposal", "proposal": "x" * 10001}, "proposal_too_long"),
        (
            "approvals/create/",
            {"kind": "internal", "title": "SYNTHETIC approval", "description": "x" * 10001},
            "description_too_long",
        ),
        (
            "office/updates/",
            {"kind": "news", "title": "SYNTHETIC update", "kads": "10.83", "body": "x" * 10001},
            "body_too_long",
        ),
    ],
)
def test_text_sent_without_a_page_is_kept_whole_or_refused(cast, route, fields, error):
    """No page posts a proposal, a description or an update: whatever sends them, the client reads all of it, and the
    update's match checks all of it, or nothing is kept."""

    def kept():
        with tenant_context(cast.A.id):
            return [model.objects.count() for model in (Decision, Approval, UpdateItem, AIJob)]

    before = kept()
    refused = post(cast, "admin", route, {"approver": cast.people["owner_a"].pk, **fields})
    assert refused.status_code == 400 and refused.json()["error"] == error
    assert kept() == before


def test_a_walkthrough_is_checked_when_the_office_asks_for_the_video(cast):
    version = report(cast.A)
    path, script = f"office/versions/{version.id}/media/", "SYNTHETIC: the quarter in one minute."
    refused = post(cast, "admin", path, {"kind": "video", "script": script, "walkthrough": [{"x": "far"}]})
    assert refused.status_code == 400 and refused.json()["error"] == "invalid_coordinates"
    with tenant_context(cast.A.id):
        assert not AIJob.objects.filter(kind="video").exists()
        assert Version.objects.get(id=version.id).script_enc == version.script_enc
    asked = post(
        cast,
        "admin",
        path,
        {"kind": "video", "script": script, "walkthrough": [{"x": 10, "y": 20, "seconds": 2}]},
    )
    assert asked.status_code == 201, asked.content
    with tenant_context(cast.A.id):
        job = AIJob.objects.get(id=asked.json()["id"])
        sent = json.loads(decrypt_text(job.input_enc, "ai-input", cast.A.id, job.id))
    assert sent["walkthrough"] == [{"x": 10, "y": 20, "seconds": 2.0}]


def test_obligation_instructions_too_long_are_refused_whole(cast):
    due = (timezone.now() + timedelta(days=7)).isoformat()
    response = post(
        cast,
        "admin",
        "office/obligations/create/",
        {"title": "SYNTHETIC filing", "action_text": "SYNTHETIC step. " * 70, "due_at": due},
    )
    with tenant_context(cast.A.id):
        created = Obligation.objects.count()
    assert 400 <= response.status_code < 500 and created == 0


def test_a_completion_from_a_page_of_an_older_revision_is_refused(cast):
    item = obligation(cast)
    assert act(cast, "admin", item, "reopen", "SYNTHETIC also the March sheet").status_code == 200
    given(current(cast, item).revision == 2, "the obligation was reopened")
    form = page(cast, "clerk", f"obligations/{item}/").content.decode()
    stale = act(cast, "clerk", item, "complete", "SYNTHETIC checked", revision=1)
    assert re.search(r'name="revision"[^>]*value="2"|value="2"[^>]*name="revision"', form)
    assert stale.status_code == 409 and current(cast, item).status == "open"


# RIGHTS-06: delegation stays within the delegator's own rights --------------------------------------------------


def test_an_owner_grants_only_rights_they_hold(cast):
    set_rights(cast, "owner_a", world.NO_PAYROLL)
    invited = post(
        cast,
        "owner_a",
        "people/invite/",
        {"email": world.unique_email("invitee"), "role": "helper", "rights": ["documents", "payroll"]},
    )
    assert invited.status_code == 403 and invited.json()["error"] == "cannot_grant_unheld_rights"
    raised = post(
        cast,
        "owner_a",
        f"people/{cast.members[('helper', 'A')].id}/rights/",
        {"rights": ["documents", "messages", "payroll"]},
    )
    assert raised.status_code == 403 and raised.json()["error"] == "cannot_grant_unheld_rights"


@pytest.mark.parametrize("label", ["clerk", "admin", "owner_a"])
def test_client_administration_cannot_change_office_or_owner_memberships(cast, label):
    response = post(
        cast, "owner_a", f"people/{cast.members[(label, 'A')].id}/rights/", {"rights": ["messages"]}
    )
    assert response.status_code == 403 and response.json()["error"] == "protected_membership"


def test_the_office_ends_an_owners_access_to_one_business_and_invites_the_next_owner(cast):
    """An owner who left or sold the business could not be removed: a lock stopped them everywhere and a
    new device opened the business again."""
    owner = cast.members[("owner_a", "A")]
    assert post(cast, "owner_a", f"people/{owner.id}/rights/", {"revoke": "true"}).status_code == 403
    assert 'value="owner"' not in page(cast, "admin", "people/").content.decode()  # while there is an owner
    ended = post(cast, "admin", f"people/{owner.id}/rights/", {"revoke": "true"})
    assert ended.status_code == 200, ended.content
    with tenant_context(cast.A.id):
        assert not Membership.objects.get(id=owner.id).active
    assert page(cast, "owner_a", "").status_code == 404
    assert 'value="owner"' in page(cast, "admin", "people/").content.decode()
    invited = post(
        cast,
        "admin",
        "people/invite/",
        {
            "email": world.unique_email("new-owner"),
            "role": "owner",
            "rights": ["messages", "documents", "people"],
        },
    )
    assert invited.status_code == 201, invited.content
    with tenant_context(cast.A.id):  # an owner sees everything, whatever the form's boxes said
        assert (
            set(Invitation.objects.get(id=link_parts(invited.json()["activation_url"])[0]).rights) == RIGHTS
        )


def test_the_office_corrects_an_owners_rights_and_makes_a_member_the_next_owner(cast):
    """An owner with the helper's two rights could not be corrected, and a representative who took the
    business over could never become its owner: their owner's link was refused at the end."""
    owner, rep = cast.members[("owner_a", "A")], cast.members[("rep", "A")]
    assert (
        post(cast, "admin", f"people/{owner.id}/rights/", {"rights": ["messages", "documents"]}).status_code
        == 200
    )
    assert post(cast, "admin", f"people/{owner.id}/rights/", {"rights": sorted(RIGHTS)}).status_code == 200
    with tenant_context(cast.A.id):
        assert set(Membership.objects.get(id=owner.id).rights) == RIGHTS
    assert (
        post(cast, "admin", f"people/{rep.id}/rights/", {"owner": "true"}).status_code == 403
    )  # one owner at a time
    assert post(cast, "admin", f"people/{owner.id}/rights/", {"revoke": "true"}).status_code == 200
    refused = post(
        cast,
        "admin",
        "people/invite/",
        {"email": cast.people["rep"].email, "role": "owner", "rights": sorted(RIGHTS)},
    )
    assert refused.status_code == 409 and refused.json()["error"] == "member_becomes_owner_here"
    assert 'name="owner" value="true"' in page(cast, "admin", "people/").content.decode()
    assert (
        post(cast, "rep", f"people/{rep.id}/rights/", {"owner": "true"}).status_code == 403
    )  # not themselves
    made = post(cast, "admin", f"people/{rep.id}/rights/", {"owner": "true"})
    assert made.status_code == 200, made.content
    with tenant_context(cast.A.id):
        member = Membership.objects.get(id=rep.id)
        assert (member.role, set(member.rights)) == ("owner", RIGHTS)
    assert page(cast, "rep", "people/").status_code == 200
    assert page(cast, "owner_a", "").status_code == 404


def test_a_client_attaches_only_a_file_they_sent_not_a_report_of_the_office(cast):
    """A helper attached the office's report to their own private message, and everyone who could not read
    that message lost the report."""
    set_rights(
        cast, "helper", ["documents", "messages", "reports"]
    )  # it reads the report: only whose file it is
    version = report(cast.A)  # stops it
    given(page(cast, "helper", f"numbers/{version.id}/").status_code == 200, "the helper reads the report")
    refused = post(
        cast, "helper", "messages/send/", {"body": "SYNTHETIC", "document_id": str(version.document_id)}
    )
    assert refused.status_code == 404
    assert page(cast, "rep", f"numbers/{version.id}/").status_code == 200


def test_only_an_owner_administers_the_people_of_a_business(cast):
    response = post(
        cast, "rep", f"people/{cast.members[('helper', 'A')].id}/rights/", {"rights": ["messages"]}
    )
    assert response.status_code == 403 and response.json()["error"] == "owner_required"


def test_a_rights_change_or_revocation_applies_to_the_next_request(cast):
    helper = cast.members[("helper", "A")].id
    assert post(cast, "owner_a", f"people/{helper}/rights/", {"rights": ["documents"]}).status_code == 200
    assert cast.client("helper").get(cast.page(cast.A, "messages/"), headers=JSON).status_code == 404
    assert cast.client("helper").get(cast.page(cast.A, "documents/"), headers=JSON).status_code == 200
    assert (
        post(
            cast, "owner_a", f"people/{helper}/rights/", {"rights": ["documents"], "revoke": True}
        ).status_code
        == 200
    )
    assert cast.client("helper").get(cast.page(cast.A, "documents/"), headers=JSON).status_code == 404


@pytest.mark.parametrize("ended", ["own device locked", "membership ended"])
def test_the_people_page_offers_no_lock_for_a_device_that_opens_nothing_any_more(cast, ended):
    if ended == "own device locked":
        device, _key = world.device(cast.owner_a, "owner_a laptop")
        assert post(cast, "owner_a", f"devices/{device.id}/revoke/").status_code == 200
        device.refresh_from_db()
        given(device.revoked_at, "the device is revoked everywhere")
    else:
        device = cast.devices["helper"]
        assert (
            post(
                cast,
                "owner_a",
                f"people/{cast.members[('helper', 'A')].id}/rights/",
                {"rights": [], "revoke": True},
            ).status_code
            == 200
        )
    html = page(cast, "owner_a", "people/").content.decode()
    given(f"devices/{cast.devices['owner_a'].id}/revoke/" in html, "the page lists live devices")
    assert f"devices/{device.id}/revoke/" not in html


# RIGHTS-07: read-only keeps reads and refuses every change ------------------------------------------------------

# The changes read-only mode lets through: turning it off again, read receipts (one notice or all of them), and
# building a download.
STILL_ALLOWED = {"security_settings", "message_read", "notification_open", "notifications_read", "bank_pack"}
CHANGES = [
    (route, name) for route, name in PERSON_ROUTES if method(name) == "POST" and name not in STILL_ALLOWED
]


def test_read_only_keeps_reads_and_can_be_turned_off_again(cast):
    assert post(cast, "admin", "office/admin/security/", {"read_only": True}).status_code == 200
    assert page(cast, "owner_a", "messages/").status_code == 200
    refused = post(cast, "owner_a", "messages/send/", {"body": "SYNTHETIC"})
    assert refused.status_code == 423 and refused.json()["error"] == "read_only"
    assert post(cast, "admin", "office/admin/security/", {"read_only": False}).status_code == 200
    send(cast, "owner_a", "SYNTHETIC after the freeze")


@pytest.mark.parametrize("route,name", CHANGES, ids=[n for _r, n in CHANGES])
def test_read_only_refuses_every_change_before_its_handler(cast, route, name):
    flags(cast, read_only=True)
    with handler_spy(view(name)) as calls:
        response = cast.client("admin").post(cast.page(cast.A, fill(route)), headers=JSON)
    assert response.status_code == 423, (name, response.status_code, response.content[:200])
    assert calls == []


@pytest.mark.parametrize("route,name", SERVICE_ROUTES, ids=[n for _r, n in SERVICE_ROUTES])
def test_read_only_refuses_every_service_call(cast, route, name):
    flags(cast, read_only=True)
    token = service_token(cast, name)
    response = Client(REMOTE_ADDR="127.0.0.1").generic(
        method(name), cast.page(cast.A, fill(route)), headers=world.worker_headers(token)
    )
    assert response.status_code == 423, (name, response.status_code, response.content[:200])


def test_a_switch_to_separate_conversations_withholds_an_answer_read_before_it(cast):
    """A page read under one shared conversation, the owner switched meanwhile, and a message meant
    for another person left with it. The last check before it leaves sees the switch."""
    from apps.businesses.models import BusinessSettings
    from apps.messaging.services import separate
    from core.errors import DomainError
    from core.policy import membership_for, still_holds

    with tenant_context(cast.A.id, cast.people["rep"].pk):
        BusinessSettings.objects.get_or_create()
        before = membership_for(cast.people["rep"], "messages")
        given(separate(before) is False, "shared as the read starts")
        BusinessSettings.objects.update(separate_conversations=True)
        with pytest.raises(DomainError):
            still_holds(before, membership_for(cast.people["rep"], "messages"))


def test_in_separate_conversations_the_office_sees_who_wrote_and_whom_it_answered(cast):
    """Two people invited by email alone were both «Πελάτης», and the office's answers named no one."""
    cast.client("owner_a").post(
        cast.page(cast.A, "people/conversations/"), {"separate": "true"}, headers=JSON
    )
    question = send(cast, "rep", "SYNTHETIC question")
    send(cast, "admin", "SYNTHETIC answer", reply_to=question)
    send(cast, "admin", "SYNTHETIC notice")
    email = cast.people["rep"].email

    def authors(who):
        rows = cast.client(who).get(cast.page(cast.A, "api/messages/"), headers=JSON).json()["messages"]
        return [
            found for row in rows for found in re.findall(r'class="message-author">([^<]*)<', row["html"])
        ]

    office = authors("admin")
    assert email in office and "Το γραφείο → " + email in office and "Το γραφείο → όλη η επιχείρηση" in office
    assert not any("→" in author or email in author for author in authors("rep"))


# A reply reaches the person it is addressed to, or is not sent ------------------------------------------------


def separate_conversations(cast):
    chosen = cast.client("owner_a").post(
        cast.page(cast.A, "people/conversations/"), {"separate": "true"}, headers=JSON
    )
    assert chosen.status_code == 200 and chosen.json()["separate"] is True, chosen.content


def recorded_reply(cast, question, who="admin"):
    """A recording the office sends in answer to a message, as the Messages form does."""
    from django.core.files.uploadedfile import SimpleUploadedFile

    return cast.client(who).post(
        cast.page(cast.A, "messages/send/"),
        {
            "body": "",
            "reply_to": question,
            "file": SimpleUploadedFile("reply.wav", wav(), content_type="audio/wav"),
        },
        headers=JSON,
    )


def told_of(cast, message=""):
    """The people given a notice of a reply (of every reply, with none named)."""
    from apps.notifications.models import Notification

    with tenant_context(cast.A.id):
        return set(
            Notification.objects.filter(event_key__startswith=f"reply:{message}").values_list(
                "recipient_id", flat=True
            )
        )


def test_a_reply_the_person_it_answers_could_not_open_is_not_sent_and_says_what_to_do(cast):
    """With separate conversations a recorded reply to a helper holding the messages
    right alone was confirmed as sent; neither the helper nor the owner could see it, and nobody was told. So was a
    written reply restricted to reports."""
    separate_conversations(cast)
    set_rights(cast, "helper", ["messages"])
    question = send(cast, "helper", "SYNTHETIC when is the filing due?")
    restricted = post(
        cast,
        "admin",
        "messages/send/",
        {"body": "SYNTHETIC the report says", "reply_to": question, "required_right": "reports"},
    )
    assert (restricted.status_code, restricted.json()["error"]) == (409, "recipient_cannot_read")
    assert "Δεν στάλθηκε" in restricted.json()["message"] and "«αναφορές»" in restricted.json()["message"]
    recorded = recorded_reply(cast, question)
    assert (recorded.status_code, recorded.json()["error"]) == (409, "recipient_cannot_read")
    assert "«έγγραφα»" in recorded.json()["message"]
    with tenant_context(cast.A.id):
        assert not Message.objects.filter(
            direction="out"
        ).exists()  # nothing kept, nothing waiting for release
        assert not Document.objects.filter(name="reply.wav").exists()
    assert told_of(cast) == set()
    # A plain answer reaches the helper, who is told; the owner's own conversation stays apart.
    answer = send(cast, "admin", "SYNTHETIC it is due on Friday", reply_to=question)
    assert answer in seen(cast, "helper") and answer not in seen(cast, "owner_a")
    assert told_of(cast, answer) == {cast.people["helper"].pk}
    # What the refusal offers: the same words to the whole business, read by those who hold the right.
    to_all = send(cast, "admin", "SYNTHETIC the report says", required_right="reports")
    assert to_all in seen(cast, "owner_a") and to_all not in seen(cast, "helper")


def test_a_recorded_reply_reaches_a_helper_who_may_open_it_and_is_judged_again_at_its_release(cast, jobs):
    """A helper who holds the documents right too can be sent a recording. The right taken away while it waited
    for its check, the release is refused and the recording stays waiting; given back, the helper alone hears it."""
    separate_conversations(cast)
    question = send(cast, "helper", "SYNTHETIC may I hear it?")
    recorded = recorded_reply(cast, question)
    assert recorded.status_code == 201 and recorded.json()["released"] is False, recorded.content
    voice = recorded.json()["id"]
    jobs.run("scan_document")
    assert voice not in seen(cast, "helper")  # not before a person confirms it
    set_rights(cast, "helper", ["messages"])
    refused = post(cast, "admin", f"office/messages/{voice}/release-voice/", {})
    assert (refused.status_code, refused.json()["error"]) == (409, "recipient_cannot_read")
    assert "«έγγραφα»" in refused.json()["message"] and "Μένει σε αναμονή" in refused.json()["message"]
    with tenant_context(cast.A.id):
        waiting = Message.objects.select_related("document").get(id=voice)
        assert waiting.released_at is None and not waiting.document.published
    assert told_of(cast, voice) == set()
    set_rights(cast, "helper", ["documents", "messages"])
    released = post(cast, "admin", f"office/messages/{voice}/release-voice/", {})
    assert released.status_code == 200 and released.json()["released"] is True, released.content
    assert voice in seen(cast, "helper") and voice not in seen(cast, "owner_a")
    assert told_of(cast, voice) == {cast.people["helper"].pk}
    assert page(cast, "helper", f"documents/{waiting.document_id}/download/").status_code == 200
    assert page(cast, "owner_a", f"documents/{waiting.document_id}/download/").status_code == 404


def test_a_reply_to_a_person_who_left_is_not_sent_and_one_that_arrived_stays_what_it_was(cast):
    """Addressed to a person whose access ended, a reply would be an answer nobody reads; said so, with the way
    to reach the business. The same sending again after a lost answer is the reply already there, whatever the
    person's access became since."""
    question = send(cast, "helper", "SYNTHETIC one more question")
    first = {"body": "SYNTHETIC answered", "reply_to": question, "client_reference": "SYNTHETIC-ref-1"}
    sent = post(cast, "admin", "messages/send/", first)
    assert sent.status_code == 201, sent.content
    with tenant_context(cast.A.id):
        Membership.objects.filter(id=cast.members[("helper", "A")].id).update(active=False)
    again = post(cast, "admin", "messages/send/", first)
    assert again.status_code == 201 and again.json()["id"] == sent.json()["id"]
    gone = post(
        cast, "admin", "messages/send/", {"body": "SYNTHETIC and one thing more", "reply_to": question}
    )
    assert (gone.status_code, gone.json()["error"]) == (409, "recipient_cannot_read")
    assert "δεν έχει πια πρόσβαση" in gone.json()["message"]
    with tenant_context(cast.A.id):
        assert Message.objects.filter(direction="out").count() == 1


# The spoken copy of a reply (the related case of F10): held until its file is clean, then judged again -----------


def spoken_copy(cast, question=None, raw=None):
    """A released reply whose spoken copy the worker has just sent back: (the reply, the job, the file)."""
    from django.core.files.uploadedfile import SimpleUploadedFile

    flags(cast, voice_replies=True)
    reply = send(
        cast,
        "admin",
        "SYNTHETIC-RELEASED-REPLY",
        reply_to=question or send(cast, "owner_a", "SYNTHETIC question"),
    )
    hub, headers = Client(REMOTE_ADDR="127.0.0.1"), world.worker_headers(cast.worker_token)
    job = hub.post(
        cast.page(cast.A, "internal/jobs/claim/"),
        {"kinds": ["voice_reply"]},
        content_type="application/json",
        headers=headers,
    ).json()["job"]
    given(job and job["kind"] == "voice_reply", "the worker holds the job of the spoken copy")
    answer = hub.post(
        cast.page(cast.A, f"internal/jobs/{job['id']}/media/"),
        {
            "lease": job["lease"],
            "model": "synthetic-voice",
            "file": SimpleUploadedFile("reply.wav", raw or wav(), content_type="audio/wav"),
        },
        headers=headers,
    )
    assert answer.status_code == 201 and answer.json()["scan_state"] == "quarantined", answer.content
    return reply, job["id"], answer.json()["id"]


def spoken(cast):
    """Business A's messages from the office that carry a file, as (id, released, the file published)."""
    with tenant_context(cast.A.id):
        return [
            (str(m.id), bool(m.released_at), m.document.published)
            for m in Message.objects.filter(direction="out").exclude(document=None).select_related("document")
        ]


def listed_as_spoken(cast, who):
    """Whether «Φωνητικά» shows `who` a row of the AI's voice."""
    return 'class="voice-note ai"' in page(cast, who, "documents/voice/").content.decode()


def test_a_spoken_copy_waits_for_its_virus_check_then_shows_once_and_nobody_is_told_twice(cast, jobs):
    """The related case of F10: the worker's audio stood in the conversation as released
    while its file was still being checked. It is held until the check ends; a clean one then shows once, under the
    words it speaks, and no second notice is sent."""
    from apps.notifications.models import Notification

    reply, job, file = spoken_copy(cast)
    with tenant_context(cast.A.id):
        told = Notification.objects.count()
        waiting = AIJob.objects.select_related("output_document").get(id=job)
        assert (waiting.status, str(waiting.output_document_id), waiting.output_document.published) == (
            "review",
            file,
            False,
        )
    assert spoken(cast) == []
    before = seen(cast, "owner_a")
    for who, path in (
        ("owner_a", "messages/"),
        ("owner_a", "documents/voice/"),
        ("admin", "documents/voice/"),
    ):
        assert file not in page(cast, who, path).content.decode(), (who, path)
    assert page(cast, "owner_a", f"documents/{file}/download/").status_code == 404
    assert not listed_as_spoken(cast, "admin") and not listed_as_spoken(cast, "owner_a")
    jobs.run("scan_document")
    ((voice, released, published),) = spoken(cast)
    assert released and published
    assert seen(cast, "owner_a") == before | {voice}
    with tenant_context(cast.A.id):
        done, words, copy = (
            AIJob.objects.get(id=job),
            Message.objects.get(id=reply),
            Message.objects.get(id=voice),
        )
        assert (done.status, done.error_code, str(done.output_document_id)) == ("applied", "", file)
        assert (copy.reply_to_id, copy.audience_person_id, copy.audience_rights) == (
            words.reply_to_id,
            words.audience_person_id,
            words.audience_rights,
        )
        assert Notification.objects.count() == told
    for who, path in (
        ("owner_a", "messages/"),
        ("owner_a", "documents/voice/"),
        ("admin", "documents/voice/"),
    ):
        assert file in page(cast, who, path).content.decode(), (who, path)
    assert page(cast, "owner_a", f"documents/{file}/download/").status_code == 200
    assert listed_as_spoken(cast, "admin") and listed_as_spoken(cast, "owner_a")
    assert jobs.run() == 0 and len(spoken(cast)) == 1  # one copy, and nothing more to come


def test_a_spoken_copy_the_virus_check_refuses_never_shows_and_the_words_stay(cast, jobs):
    """The related case of F10: a spoken copy the check refused stood in the conversation with nothing to play. It
    never gets there now; the written reply is what it was."""
    from tests.conftest import MALWARE_MARKER

    reply, job, file = spoken_copy(cast, raw=wav() + MALWARE_MARKER)
    before = seen(cast, "owner_a")
    jobs.run("scan_document")
    assert spoken(cast) == [] and seen(cast, "owner_a") == before and reply in before
    with tenant_context(cast.A.id):
        dropped = AIJob.objects.select_related("output_document").get(id=job)
        assert (dropped.status, dropped.error_code) == ("failed", "audio_rejected")
        assert (dropped.output_document.scan_state, dropped.output_document.published) == ("rejected", False)
    for who in ("owner_a", "admin"):
        assert file not in page(cast, who, "documents/voice/").content.decode(), who
        assert not listed_as_spoken(cast, who), who


@pytest.mark.parametrize(
    "change, code",
    [
        ("its words changed", "source_changed"),
        ("its 30 days ended", "source_changed"),
        ("spoken copies were switched off", "voice_replies_off"),
        ("AI was paused", "voice_replies_off"),
        ("the piece was switched off", "voice_replies_off"),
        ("its listener left the business", "recipient_cannot_read"),
    ],
)
def test_a_spoken_copy_is_dropped_when_what_let_it_be_made_no_longer_holds_at_the_end_of_its_check(
    cast, jobs, settings, change, code
):
    """The related case of F10: judged again when its check ends, as a recording is at its release. The words are
    not as released any more, the business or the installation no longer wants spoken copies, or the person the
    reply was written to can no longer open it: the copy is dropped, shown to nobody, and nobody is told."""
    from core.runtime import encrypt_text

    question = None
    if change == "its listener left the business":
        separate_conversations(cast)
        question = send(cast, "helper", "SYNTHETIC may I hear it?")
    reply, job, file = spoken_copy(cast, question)
    told = told_of(cast)
    with tenant_context(cast.A.id):
        if change == "its words changed":
            Message.objects.filter(id=reply).update(
                body_enc=encrypt_text("SYNTHETIC other words", "message", cast.A.id, reply)
            )
        elif change == "its 30 days ended":
            Message.objects.filter(id=reply).update(purged_at=timezone.now())
        elif change == "its listener left the business":
            Membership.objects.filter(id=cast.members[("helper", "A")].id).update(active=False)
    if change == "spoken copies were switched off":
        flags(cast, voice_replies=False)
    elif change == "AI was paused":
        flags(cast, ai_paused=True)
    elif change == "the piece was switched off":
        settings.AI_KINDS = set(settings.AI_KINDS) - {"voice_reply"}
    jobs.run("scan_document")
    assert spoken(cast) == [] and told_of(cast) == told
    with tenant_context(cast.A.id):
        dropped = AIJob.objects.select_related("output_document").get(id=job)
        assert (dropped.status, dropped.error_code) == ("stale", code)
        assert (dropped.output_document.scan_state, dropped.output_document.published) == ("clean", False)
    assert file not in page(cast, "admin", "documents/voice/").content.decode()
    assert not listed_as_spoken(cast, "admin")


def test_a_dropped_spoken_copy_leaves_the_server_with_the_abandoned_files_and_a_waiting_one_stays(
    cast, jobs, settings
):
    """The file of a spoken copy that was dropped is shown to nobody, so it goes at the next sweep that removes
    (the relay's rule for a worker's output no job waits for). One still waiting for its check is not touched."""
    from apps.relay.services import sweep

    _reply, _job, dropped = spoken_copy(cast)
    flags(cast, voice_replies=False)
    jobs.run("scan_document")
    flags(cast, voice_replies=True)
    _reply, _job, waiting = spoken_copy(cast)
    settings.RELAY_PURGE = True
    with tenant_context(cast.A.id):
        lock_audit_chain()
        sweep()
        gone = dict(Document.objects.filter(id__in=[dropped, waiting]).values_list("id", "purged_at"))
    assert {str(key): bool(value) for key, value in gone.items()} == {dropped: True, waiting: False}
