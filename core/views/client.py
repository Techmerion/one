"""Workflow views: client."""

from apps.approvals.models import Approval
from apps.approvals.services import visible_approvals
from apps.audit.services import record
from apps.businesses.models import Business
from apps.businesses.models import Membership
from apps.decisions.models import Decision
from apps.notifications.models import Notification
from apps.numbers.display import present
from apps.numbers.models import Dataset
from apps.publishing.models import Version
from apps.updates.models import UpdateItem
from core.errors import DomainError
from core.http import endpoint
from core.policy import OFFICE
from core.runtime import decrypt_text
from core.runtime import encrypt_text
from core.validation import deep_link
from django.conf import settings
from django.db.models import Q
from django.http import Http404
from django.http import HttpResponse
from django.http import JsonResponse
from django.shortcuts import render
from django.utils import timezone
import json
from ._shared import _views, context, input_data, respond
from .messages import message_path
from .people import _invited


def _latest_report(request):
    """The newest report this person may read: twenty at a time until one is found."""
    from apps.publishing.services import readable_versions

    if "reports" not in request.membership.rights:
        return None
    published = (
        Version.objects.filter(
            status="published",
            document__purged_at__isnull=True,
            deliverable__right__in=request.membership.rights,
        )
        .select_related("deliverable")
        .order_by("-published_at", "-id")
    )
    for start in range(0, 10_000, 20):
        chunk = list(published[start : start + 20])
        found = readable_versions(request.user, request.membership, chunk)
        if found or len(chunk) < 20:
            return next(iter(found), None)
    return None


def _with_instructions(items, office):
    """Each deadline with its words as this reader meets them (`instructions`: obligations.words_for) and whole
    (`all_words`), from which the calendar's card takes the office's latest note."""
    from apps.obligations.services import instructions, words_for

    items = list(items)
    for item in items:
        item.all_words = instructions(item)
        item.instructions = words_for(item, office, item.all_words)
    return items


@endpoint("today")
def today(request, business_id):
    from apps.numbers.kpis import picture
    from apps.numbers.models import MonthFigures
    from apps.numbers.services import quarterly
    from apps.obligations.agenda import agenda
    from apps.obligations.document_requests import current as asked
    from apps.obligations.services import DONE, payment, payment_note, visible

    rights = request.membership.rights
    decisions = (
        list(Decision.objects.filter(confirmed_at__isnull=True).order_by("created_at"))
        if "decisions" in rights
        else []
    )
    approvals = list(
        visible_approvals(request.user, Approval.objects.filter(approver=request.user, decision="pending"))
        if "approvals" in rights
        else []
    )
    # Two things, one under the other: the latest period as the office's quarterly report draws it, then a calendar.
    # Every deadline not yet complete, the payments with their codes to copy, the documents the office asked for and
    # this person's approvals and decisions stand on their day there (apps/obligations/agenda.py) instead of in
    # standing lists. The folder, the bank folder and the messages are in the menu and are not repeated here. ΦΜΥ and
    # ΕΦΚΑ payments only reach people with the payroll right.
    deadlines = _with_instructions(
        visible(rights).exclude(status__in=DONE).order_by("due_at"), request.membership.role in OFFICE
    )
    for item in deadlines:
        item.payment = payment(item)
        item.asked = payment_note(item, item.all_words)  # what the office wrote, sending a payment back
    return render(
        request,
        "today.html",
        context(
            request,
            business_id,
            "today",
            picture=picture(MonthFigures.objects.all(), quarterly()) if "reports" in rights else None,
            latest=_latest_report(request),
            calendar=agenda(
                timezone.localdate(),
                request.GET.get("month"),
                request.GET.get("day"),
                obligations=deadlines,
                # The documents the office asked for, each person's own files on them (document_requests.present).
                requests=asked(rights, viewer=None if request.membership.role in OFFICE else request.user),
                approvals=approvals,
                decisions=decisions,
            ),
        ),
    )


@endpoint("numbers", right="reports")
def numbers(request, business_id):
    from apps.numbers.kpis import kpis, year_table
    from apps.numbers.models import MonthFigures
    from apps.numbers.services import quarterly
    from apps.publishing.services import readable_versions

    versions = readable_versions(
        request.user,
        request.membership,
        Version.objects.filter(status="published", document__purged_at__isnull=True).select_related(
            "deliverable"
        ),
    )  # its file left: its page too
    readable = {v.id for v in versions}
    # The months of one χρήση, the latest by default; an earlier one from its year.
    rows = list(MonthFigures.objects.all())
    by_quarter = quarterly()
    figures = kpis(rows, by_quarter)
    table = None
    if figures:
        year = request.GET.get("year", "")
        year = int(year) if year.isdigit() and int(year) in figures["years"] else figures["years"][0]
        table = year_table(rows, year, timezone.localdate(), by_quarter)
    return render(
        request,
        "numbers.html",
        context(
            request,
            business_id,
            "numbers",
            versions=versions,
            figures=figures,
            table=table,
            datasets=[
                present(d)
                for d in Dataset.objects.filter(
                    version__status="published", version__deliverable__right__in=request.membership.rights
                ).select_related("version")
                if d.version_id in readable
            ],
        ),
    )


@endpoint("version", right="reports")
def version_detail(request, business_id, object_id):
    from apps.publishing.services import current_version, readable_versions

    # The lock the read's record takes, taken before the version is read: a withdrawal it waited behind is then seen,
    # never its summary shown from the version read before.
    _views().lock_audit_chain()
    version = (
        Version.objects.select_related("document", "deliverable")
        .filter(
            id=object_id,
            status__in=["published", "superseded"],
            deliverable__right__in=request.membership.rights,
        )
        .first()
    )
    if not version or not readable_versions(request.user, request.membership, [version]):
        raise Http404
    if version.document.purged_at:  # its 30 days passed: the page goes with the file
        from apps.relay.services import gone

        raise gone()
    record("publication.read", version.id, request.user, {"version": version.number})
    from apps.documents.unopened import opened

    opened(request.membership, [version.document])  # the office's count of files nobody there opened, at once
    # Withdrawn versions are left out like their pages: their notes stayed readable here.
    history = readable_versions(
        request.user,
        request.membership,
        Version.objects.filter(
            deliverable=version.deliverable,
            status__in=["published", "superseded"],
            document__purged_at__isnull=True,
        )
        .select_related("deliverable")
        .order_by("-number"),
    )
    for item in history:
        item.change_note = decrypt_text(item.change_note_enc, "version-change-note", business_id, item.id)
    from apps.documents.services import available_until

    older = version.status == "superseded"
    current, stands = current_version(request.user, request.membership, version) if older else (None, False)
    return render(
        request,
        "version.html",
        context(
            request,
            business_id,
            "numbers",
            version=version,
            summary=decrypt_text(version.summary_enc, "version-summary", business_id, version.id),
            history=history,
            until=available_until(version.document),
            older=older,
            current=current,
            stands=stands,
        ),
    )


@endpoint("obligation", right="tasks")
def obligation_detail(request, business_id, object_id):
    from apps.obligations.services import payment, visible

    item = visible(request.membership.rights).filter(id=object_id).first()
    if not item:
        raise Http404
    # The office's verification note is the office's record: the client sees when, not what.
    shown = item.verified_at and request.membership.role in OFFICE
    note = decrypt_text(item.verification_note_enc, "obligation-note", business_id, item.id) if shown else ""
    item = _with_instructions([item], request.membership.role in OFFICE)[0]
    item.payment = payment(item)
    # Said paid, or verified: nothing on the page asks for the money any more (D2 of the review).
    item.declared = bool(item.payment) and item.status == "received"
    item.settled = bool(item.payment) and item.status in {"complete", "cancelled"}
    return render(
        request,
        "obligation.html",
        context(request, business_id, "today", obligation=item, verification_note=note),
    )


@endpoint("obligation_action", methods=("POST",), right="tasks")
def obligation_act(request, business_id, object_id):
    from apps.obligations.services import act

    data = input_data(request)
    item = act(request.user, object_id, data.get("action"), data.get("note", ""), data.get("revision"))
    return respond(request, {"status": item.status}, deep_link(business_id, f"obligations/{item.id}/"))


@endpoint("updates", right="updates")
def updates(request, business_id):
    items = []
    for item in (
        UpdateItem.objects.filter(status="published")
        .exclude(expires_at__lte=timezone.now())
        .order_by("-created_at")
    ):
        items.append(
            {
                "item": item,
                "body": decrypt_text(item.body_enc, "update", business_id, item.id),
                "reason": decrypt_text(item.match_reason_enc, "update-reason", business_id, item.id),
            }
        )
    return render(request, "updates.html", context(request, business_id, "updates", items=items))


@endpoint("business")
def business(request, business_id):
    decisions = []
    for item in Decision.objects.order_by("-created_at") if "decisions" in request.membership.rights else []:
        decisions.append(
            {"item": item, "proposal": decrypt_text(item.proposal_enc, "decision", business_id, item.id)}
        )
    from datetime import timedelta
    from apps.approvals.services import AUTHORITIES, authorisation, followed_approvals, with_reports

    # What is open and recent answers; older ones, a filing authorisation's exact words among them, one click away.
    everything = request.GET.get("all") == "1"
    recent = (
        Q() if everything else Q(decision="pending") | Q(decided_at__gte=timezone.now() - timedelta(days=90))
    )
    followed = (
        followed_approvals(request.user, request.membership)
        if "approvals" in request.membership.rights
        else None
    )
    approvals = (
        with_reports(visible_approvals(request.user, followed.filter(recent))) if followed is not None else []
    )
    older = followed is not None and not everything and followed.exclude(recent).exists()
    for item in approvals:
        item.description = decrypt_text(item.description_enc, "approval", business_id, item.id)
        item.comment = decrypt_text(item.comment_enc, "approval-comment", business_id, item.id)
        item.authorisation = authorisation(item)
        item.authority_label = AUTHORITIES.get(item.authority, "")
    return render(
        request,
        "business.html",
        context(
            request, business_id, "business", decisions=decisions, approvals=approvals, older_approvals=older
        ),
    )


@endpoint("decision_confirm", methods=("POST",), right="decisions")
def decision_confirm(request, business_id, object_id):
    from apps.decisions.services import confirm

    data = input_data(request)
    item = confirm(request.user, object_id, int(data.get("version", 0)))
    return respond(
        request,
        {"confirmed_at": item.confirmed_at.isoformat()},
        deep_link(business_id, "business/"),
        message="Καταγράφηκε ότι συμφωνείτε.",
    )


@endpoint("approval_decide", methods=("POST",), right="approvals")
def approval_decide(request, business_id, object_id):
    from apps.approvals.services import decide

    data = input_data(request)
    item = decide(
        request.user,
        object_id,
        data.get("decision"),
        int(data.get("version", 0)),
        data.get("comment", ""),
        data.get("digest", ""),
    )
    # The office is told only of what it follows (approvals.followed_approvals): not of one the client's people asked
    # of each other, and the page says so only when someone there was told.
    told = item.office_told > 0
    return respond(
        request,
        {"decision": item.decision},
        deep_link(business_id, "business/"),
        message="Η απόφασή σας καταγράφηκε." + (" Το γραφείο ενημερώθηκε." if told else ""),
    )


@endpoint("calendar", right="tasks")
def calendar(request, business_id):
    from apps.obligations.services import ics_calendar

    response = HttpResponse(
        ics_calendar(request.membership.rights, request.membership.role in OFFICE),
        content_type="text/calendar; charset=utf-8",
    )
    response["Content-Disposition"] = 'attachment; filename="Techmerion-Calendar.ics"'
    return response


# counts=False here and on notifications_read: none of the office's numbers reads whether a notice was opened
# (core/digest.py FIELDS), so opening one does not count the client again, as with message_read.
@endpoint("notification_open", methods=("POST",), write=False, counts=False)
def notification_open(request, business_id, object_id):
    from apps.notifications.services import opened

    # Only a notice shown in the app opens here. An email's id is in its Message-ID, and opening it here would
    # rewrite that send's evidence (a lost or refused mail shown as opened).
    items = Notification.objects.filter(id=object_id, recipient=request.user, channel="inapp")
    item = items.first()
    if not item:
        raise Http404
    opened(items)
    path = message_path(item.path)
    return respond(request, {"path": path}, path)


@endpoint("notifications")
def notifications_page(request, business_id):
    """The person's notices, newest first, each with its kind, and one
    kind at a time when they choose."""
    from apps.notifications.display import KIND_LABELS, notice_kind

    items = list(
        Notification.objects.filter(recipient=request.user, channel="inapp").order_by("-created_at")[:300]
    )
    for item in items:
        item.kind = notice_kind(item.event_key)
        item.kind_label = KIND_LABELS[item.kind]
    kinds = [
        (key, label, sum(1 for i in items if i.kind == key))
        for key, label in KIND_LABELS.items()
        if any(i.kind == key for i in items)
    ]
    kind = request.GET.get("kind", "")
    kind = kind if kind in KIND_LABELS else ""
    from apps.accounts.models import Device

    # The person's own devices, to lock a lost one from the other.
    mine = Device.objects.filter(person=request.user, revoked_at__isnull=True).order_by("created_at")
    return render(
        request,
        "notifications.html",
        context(
            request,
            business_id,
            "notifications",
            kinds=kinds,
            kind=kind,
            total=len(items),
            notifications=[i for i in items if not kind or i.kind == kind][:150],
            my_devices=mine,
            this_device=request.device.id,
        ),
    )


@endpoint("notifications_read", methods=("POST",), write=False, counts=False)
def notifications_read(request, business_id):
    """«Σήμανση όλων ως αναγνωσμένων»: every in-app notice of this person here, read."""
    from apps.notifications.services import opened

    count = opened(
        Notification.objects.filter(recipient=request.user, channel="inapp", opened_at__isnull=True)
    )
    return respond(
        request,
        {"opened": count},
        deep_link(business_id, "notifications/"),
        message="Όλες οι ειδοποιήσεις σημειώθηκαν ως αναγνωσμένες."
        if count
        else "Δεν υπήρχαν νέες ειδοποιήσεις.",
    )


@endpoint("notification_preferences", methods=("POST",))
def notification_preferences(request, business_id):
    member = Membership.objects.select_for_update().get(id=request.membership.id)
    member.updates_opt_out = input_data(request).get("updates") not in (True, "true", "1", "on")
    member.save(update_fields=["updates_opt_out", "updated_at"])
    record("notifications.preferences", member.id, request.user, {"updates": not member.updates_opt_out})
    return respond(request, {"updates": not member.updates_opt_out}, deep_link(business_id, "notifications/"))


@endpoint("extra_device", methods=("POST",), phased=True)
def extra_device(request, business_id):
    from apps.accounts.services import extra_device_invitation, request_extra_device

    data = input_data(request)
    with request.tenant(lock=True):
        if request.membership.role not in OFFICE:
            request_extra_device(request.user)
            return JsonResponse(
                {
                    "requested": True,
                    "message": "Το γραφείο θα σας καλέσει για να ενεργοποιήσει τη νέα συσκευή.",
                },
                status=202,
            )
        item, token = extra_device_invitation(
            request.user, data.get("person_id"), data.get("replace") in (True, "true", "1", "on")
        )
        business = Business.objects.get(id=business_id)
    return _invited(
        request, business, item, token, "Ο σύνδεσμος της νέας συσκευής εκδόθηκε."
    )  # the full address (it was a path)


@endpoint("push_register", methods=("POST",))
def push_register(request, business_id):
    from apps.accounts.models import ChannelBinding
    from core.net import trusted_push_endpoint
    from core.crypto import token_digest

    data = input_data(request)
    kind = data.get("kind")
    address = data.get("address")
    if kind != "webpush":
        raise DomainError("invalid_push_kind")
    if (
        not isinstance(address, dict)
        or not trusted_push_endpoint(address.get("endpoint", ""))
        or not {"auth", "p256dh"} <= set(address.get("keys", {}))
    ):
        raise DomainError("invalid_push_subscription")
    value = json.dumps(address, sort_keys=True)
    key = token_digest(settings.TOKEN_PEPPER, str(business_id) + ":" + kind + ":" + value, "push-binding")
    binding = ChannelBinding.objects.filter(address_hash=key).first()
    # The same browser activated again keeps its subscription: the binding its locked device left is this device's now.
    # A live binding of another device or person stays refused.
    if binding and (
        binding.person_id != request.user.pk
        or binding.device_id != request.device.id
        and binding.revoked_at is None
    ):
        raise DomainError("push_binding_conflict", status=409)
    binding = binding or ChannelBinding(
        person=request.user, business_id=business_id, channel=kind, address_hash=key, device=request.device
    )
    binding.device = request.device
    binding.address_enc = encrypt_text(value, "channel", business_id, binding.id)
    binding.revoked_at = None
    binding.save()
    record("push.registered", binding.id, request.user)
    return JsonResponse({"registered": True})
