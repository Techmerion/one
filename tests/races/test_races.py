"""JOB-01, RIGHTS-07, AUDIT-02 and JOB-03 under real concurrency: a write that waited for a lock re-reads what the
lock protects, writers at once keep one audit chain, two couriers send a notice once, and the races found in review."""

import threading
import time
import uuid
import pytest
from django.test import Client
from django.utils import timezone
from core.tenancy import tenant_context
from apps.accounts.models import Device, Invitation, ServiceCredential
from apps.audit.models import AuditEvent
from apps.audit.services import lock_audit_chain, record, verify_chain
from apps.businesses.models import BusinessSettings, FirmStaff, Membership
from apps.businesses.services import assign_staff, deactivate_staff, reinstate_staff
from apps.messaging.models import Message
from apps.notifications.channels import DeliveryResult
from apps.notifications.services import deliver_one, notify
from tests.support import world
from tests.support.acts import post
from tests.support.ceremony import JSON, Browser, link_parts
from tests.support.defects import given
from .conftest import Worker, waiting_on_locks

pytestmark = pytest.mark.race


def message(cast, who="owner_a", business=None):
    return Worker(
        lambda: post(cast, who, "messages/send/", {"body": "SYNTHETIC must not land"}, business=business)
    )


def claim(cast):
    return Worker(
        lambda: Client(REMOTE_ADDR="127.0.0.1").post(
            cast.page(cast.A, "internal/jobs/claim/"),
            {"kinds": ["draft_reply"]},
            content_type="application/json",
            headers=world.worker_headers(cast.worker_token),
        )
    )


def held(cast, request, change):
    """`request` starts while business A is locked and `change` is made; it must wait, then see the change."""
    with tenant_context(cast.A.id):
        lock_audit_chain()
        change()
        request.start()
        waiting_on_locks(1)
    return request.outcome()


# RIGHTS-07 and JOB-01: a waiting write re-reads -----------------------------------------------------------------


def test_a_write_waiting_while_the_business_is_frozen_is_refused(cast):
    write = held(cast, message(cast), lambda: BusinessSettings.objects.update(read_only=True))
    assert write.error is None and write.result.status_code == 423
    with tenant_context(cast.A.id):
        assert not Message.objects.exists()


def test_a_service_call_waiting_while_the_business_is_frozen_is_refused(cast):
    from apps.ai_jobs.models import AIJob
    from apps.ai_jobs.services import enqueue

    with tenant_context(cast.A.id):
        job = enqueue("draft_reply", "message", cast.A.id, {"q": "SYNTHETIC"})
    call = held(cast, claim(cast), lambda: BusinessSettings.objects.update(read_only=True))
    assert call.error is None and call.result.status_code == 423
    with tenant_context(cast.A.id):
        assert AIJob.objects.get(id=job.id).status == "queued"


@pytest.mark.parametrize("revocation", ["device locked", "membership ended"])
def test_a_write_waiting_behind_a_revocation_is_refused(cast, revocation):
    def revoke():
        if revocation == "device locked":
            Device.objects.filter(id=cast.devices["owner_a"].id).update(revoked_at=timezone.now())
        else:
            Membership.objects.filter(person=cast.owner_a).update(active=False)

    write = held(cast, message(cast), revoke)
    assert write.error is None and write.result.status_code in (401, 403, 404)
    with tenant_context(cast.A.id):
        assert not Message.objects.exists()


def test_a_service_call_waiting_behind_its_credentials_revocation_is_refused(cast):
    from apps.ai_jobs.models import AIJob
    from apps.ai_jobs.services import enqueue

    with tenant_context(cast.A.id):
        job = enqueue("draft_reply", "message", cast.A.id, {"q": "SYNTHETIC"})

    def revoke():
        ServiceCredential.objects.filter(id=cast.worker.id).update(revoked_at=timezone.now())

    # Skip the throttled credential update so the claim waits on the business lock in its second phase.
    ServiceCredential.objects.filter(id=cast.worker.id).update(last_seen_at=timezone.now())
    call = held(cast, claim(cast), revoke)
    assert call.error is None and call.result.status_code == 401
    with tenant_context(cast.A.id):
        assert AIJob.objects.get(id=job.id).status == "queued"


def test_a_write_for_another_business_does_not_wait(cast):
    write = message(cast, "owner_b", business=cast.B)
    with tenant_context(cast.A.id):
        lock_audit_chain()
        write.start()
        write.join(10)
        assert not write.is_alive(), "a write for business B waited on business A's lock"
    assert write.result.status_code == 201


# AUDIT-02 and JOB-03 ---------------------------------------------------------------------------------------------


def test_audit_writers_at_once_keep_one_chain(cast):
    def write(number):
        with tenant_context(cast.A.id):
            record("synthetic.race", uuid.uuid4(), None, {"number": number}, "system")

    writers = [Worker(lambda number=number: write(number)) for number in range(8)]
    for writer in writers:
        writer.start()
    for writer in writers:
        assert writer.outcome().error is None, repr(writer.error)
    with tenant_context(cast.A.id):
        sequences = list(AuditEvent.objects.order_by("sequence").values_list("sequence", flat=True))
        assert (
            verify_chain()["valid"]
            and sequences == list(range(1, len(sequences) + 1))
            and len(sequences) >= 8
        )


def test_two_couriers_at_once_send_a_notice_once(cast):
    with tenant_context(cast.A.id):
        notify(cast.owner_a, "synthetic:1", "Διαβάστε.", f"/b/{cast.A.id}/", channels=["email"])
    sent, lock = [], threading.Lock()

    def provider(channel, destination, text, path, notification_id):
        with lock:
            sent.append(notification_id)
        time.sleep(0.5)  # the second courier arrives while the first is still sending
        return DeliveryResult("sent", "synthetic-" + notification_id)

    couriers = [Worker(lambda: deliver_one(cast.A.id, provider=provider)) for _ in range(2)]
    for courier in couriers:
        courier.start()
    for courier in couriers:
        assert courier.outcome().error is None, repr(courier.error)
    assert len(sent) == 1


# Races found in review ----------------------------------------------------------------------------------------------------


def test_two_reinstatements_leave_the_firm_role_and_the_memberships_agreeing(cast):
    clerk = FirmStaff.objects.get(person=cast.clerk)
    deactivate_staff(cast.admin, clerk.id)
    promote = Worker(lambda: reinstate_staff(cast.admin, clerk.id, role="admin"))
    with tenant_context(cast.A.id):
        lock_audit_chain()  # business A is busy: the promotion's role follow waits here
        promote.start()
        waiting_on_locks(1)
        again = Worker(
            lambda: (
                deactivate_staff(cast.admin, clerk.id),
                reinstate_staff(cast.admin, clerk.id, role="staff"),
            )
        )
        again.start()
        again.settled(waiters=2)  # done, or waiting behind the promotion
    given(promote.outcome().error is None, repr(promote.error))
    given(again.outcome().error is None, repr(again.error))
    with tenant_context(cast.A.id):
        member = Membership.objects.get(person=cast.clerk).role
    assert (FirmStaff.objects.get(id=clerk.id).role, member) == ("staff", "staff")


def test_an_assignment_racing_a_reinstatement_takes_the_reinstated_role(cast, monkeypatch):
    clerk = FirmStaff.objects.get(person=cast.clerk)
    reached, go = threading.Event(), threading.Event()
    from apps.businesses import services

    real = services._assignable

    def paused(*args, **kwargs):  # the assignment stops after reading the staff member's role
        found = real(*args, **kwargs)
        reached.set()
        go.wait(20)
        return found

    monkeypatch.setattr(services, "_assignable", paused)
    assign = Worker(lambda: assign_staff(cast.admin, clerk.id, cast.B.id, ["documents", "messages"]))
    assign.start()
    given(reached.wait(20), "the assignment read the role")
    promote = Worker(
        lambda: (deactivate_staff(cast.admin, clerk.id), reinstate_staff(cast.admin, clerk.id, role="admin"))
    )
    promote.start()
    promote.settled()  # done, or waiting behind the assignment
    go.set()
    given(assign.outcome().error is None and promote.outcome().error is None, (assign.error, promote.error))
    with tenant_context(cast.B.id):
        member = Membership.objects.get(person=cast.clerk).role
    assert (FirmStaff.objects.get(id=clerk.id).role, member) == ("admin", "admin")


# A link finished on the browser's own signed-in device -----------------------------------------------------


def second_business(cast):
    """A browser that serves business A as a new helper's device, and a link to business B for the same person:
    (browser, its PIN, its device id, the link to B)."""
    email = world.unique_email("two-businesses")
    links = []
    # Both the office's: a key made with a client owner's link stops when its person joins B.
    for by, business in (("admin", cast.A), ("admin", cast.B)):
        response = cast.client(by).post(
            cast.page(business, "people/invite/"),
            {"email": email, "role": "helper", "rights": "documents,messages"},
            headers=JSON,
        )
        assert response.status_code == 201, response.content
        links.append(link_parts(response.json()["activation_url"]))
    browser = Browser()
    first, pin = browser.activate(*links[0])
    given(first.status_code == 200, first.content)
    return browser, pin, first.json()["device_id"], links[1]


def test_a_link_finished_on_a_device_revoked_meanwhile_is_refused_and_not_spent(cast, monkeypatch):
    browser, _pin, device_id, (invitation_id, token) = second_business(cast)
    reached, go = threading.Event(), threading.Event()
    from apps.accounts import services

    real, looks = services._browser_device, []

    def paused(*args):  # the activation stops once it found the signed-in device, before it locks it
        found = real(*args)
        looks.append(found)
        if len(looks) == 2:  # the finish's first look (the link's start looked once before)
            reached.set()
            go.wait(20)
        return found

    monkeypatch.setattr(services, "_browser_device", paused)
    finish = Worker(lambda: browser.activate(invitation_id, token)[0])
    finish.start()
    given(reached.wait(20), "the activation found the signed-in device")
    Device.objects.filter(id=device_id).update(
        revoked_at=timezone.now()
    )  # a revocation that commits meanwhile
    go.set()
    response = finish.outcome().result
    assert response.status_code == 409 and response.json()["error"] == "device_revoked"
    assert Invitation.objects.get(id=invitation_id).used_at is None


def test_a_link_finished_while_the_same_device_signs_in_does_not_deadlock(cast, monkeypatch):
    browser, pin, _device_id, (invitation_id, token) = second_business(cast)
    other_tab = Browser()  # the same browser's device key, in a second tab that signs in
    other_tab.client.cookies["device_key"] = browser.cookie("device_key")
    reached, go = threading.Event(), threading.Event()
    from apps.accounts import services

    real = services.bind_session

    def paused(*args):  # sign-in stops holding the device, before it updates the person (last login)
        if not reached.is_set():
            reached.set()
            go.wait(20)
        return real(*args)

    monkeypatch.setattr(services, "bind_session", paused)
    sign_in = Worker(lambda: other_tab.sign_in(pin))
    sign_in.start()
    given(reached.wait(20), "the sign-in holds the device")
    finish = Worker(lambda: browser.activate(invitation_id, token)[0])
    finish.start()
    finish.settled()  # waiting behind the sign-in
    go.set()
    given(sign_in.outcome().error is None and finish.outcome().error is None, (sign_in.error, finish.error))
    assert (sign_in.result.status_code, finish.result.status_code) == (200, 200), (
        sign_in.result.content,
        finish.result.content,
    )


def test_a_question_finished_while_its_file_leaves_waits_for_the_file(cast, monkeypatch):
    """The worker's release gate ran without the business lock, so a question finished between its
    check and its answer still let the file of a job already stale leave."""
    from apps.ai_jobs import services
    from apps.ai_jobs.models import AIJob
    from apps.messaging.models import Task
    from apps.messaging.services import end_question
    from tests.support.acts import send
    from tests.support.content import report
    from .conftest import lock_waiters

    report(cast.A)
    question = send(cast, "rep", "SYNTHETIC question")
    job = claim(cast).fn().json()["job"]
    given(job and job["kind"] == "draft_reply", "the worker holds the draft job")
    with tenant_context(cast.A.id):
        file_id = next(key for key in AIJob.objects.get(id=job["id"]).source_snapshot if ":" not in key)
    original, calls, in_gate, go_on = services.input_document, [], threading.Event(), threading.Event()

    def checked(*args):
        document = original(*args)
        calls.append(1)
        if len(calls) == 2:  # the release gate has checked; the answer is not out yet
            in_gate.set()
            go_on.wait(10)
        return document

    monkeypatch.setattr(services, "input_document", checked)
    read = Worker(
        lambda: Client(REMOTE_ADDR="127.0.0.1").get(
            cast.page(cast.A, f"internal/jobs/{job['id']}/documents/{file_id}/"),
            headers={**world.worker_headers(cast.worker_token), "X-Job-Lease": job["lease"]},
        )
    )
    read.start()
    assert in_gate.wait(10)

    def finish():
        with tenant_context(cast.A.id):
            lock_audit_chain()
            Task.objects.filter(message_id=question).update(status="closed", updated_at=timezone.now())
            end_question(question)

    done = Worker(finish)
    done.start()
    waited = lock_waiters(1, 2.0)
    go_on.set()
    read.outcome()
    done.outcome()
    assert waited, "the question's end did not wait for the file being released"
    assert read.error is None and done.error is None and read.result.status_code == 200


def test_two_invitations_for_one_person_at_once_leave_one_working_link(cast):
    """Two unversioned first invitations race. Only the first may establish the grant."""
    email = world.unique_email("pressed-twice")

    def send():
        return post(
            cast, "admin", "people/invite/", {"email": email, "role": "helper", "rights": ["documents"]}
        )

    senders = [Worker(send) for _ in range(2)]
    for sender in senders:
        sender.start()
    for sender in senders:
        assert sender.outcome().error is None, repr(sender.error)
    assert sorted(sender.result.status_code for sender in senders) == [201, 409]
    granted = next(sender.result for sender in senders if sender.result.status_code == 201)
    outdated = next(sender.result for sender in senders if sender.result.status_code == 409)
    assert outdated.json()["error"] == "invitation_changed_since"
    live = Invitation.objects.get(person__email=email)
    assert live.revoked_at is None and str(live.id) == granted.json()["invitation_id"]
    assert Browser().activate(*link_parts(granted.json()["activation_url"]))[0].status_code == 200


def test_one_form_sent_twice_at_once_makes_one_request(cast):
    """The answer to a filing request is lost and the page sends the form again while the
    first sending is still being written. Writes of one client run one at a time, so the second finds the first: one
    request, its approver told once, and both sendings answered with it."""
    from apps.approvals.models import Approval
    from apps.notifications.models import Notification

    form = {
        "kind": "office_prepared",
        "title": "SYNTHETIC " + uuid.uuid4().hex,
        "approver": cast.owner_a.pk,
        "authority": "taxisnet",
        "period": "2026-09",
        "client_reference": str(uuid.uuid4()),
    }
    senders = [Worker(lambda: post(cast, "admin", "approvals/create/", form)) for _ in range(2)]
    with tenant_context(cast.A.id):
        lock_audit_chain()  # both wait here, so they are truly at once
        for sender in senders:
            sender.start()
        waiting_on_locks(2)
    for sender in senders:
        assert sender.outcome().error is None, repr(sender.error)
    assert sorted(sender.result.status_code for sender in senders) == [200, 201]
    assert len({sender.result.json()["id"] for sender in senders}) == 1
    with tenant_context(cast.A.id):
        item = Approval.objects.get(title=form["title"])
        assert (
            Notification.objects.filter(
                recipient=cast.owner_a, channel="inapp", event_key__startswith=f"approval:{item.id}:"
            ).count()
            == 1
        )
