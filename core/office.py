"""Firm-level office pages: the office's start page (every client and what waits in each), a new client, the staff.

These routes are not under /b/<business>/: they act for the office as a whole. Each one authenticates the device and
requires current FirmStaff status (admin where noted). Lists of clients are read outside any client's space, from the
person's own rows only (their memberships, their devices' access, their counts and notices: audit 0008), by the rules
every client page applies; anything that changes a client happens inside that client's own tenant context, with that
business's membership rights. No owner connection, no row_security=off, no cross-firm results."""

import json
import re
import uuid
from datetime import timedelta
from functools import wraps
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.db import transaction
from django.http import Http404, JsonResponse
from django.shortcuts import render
from django.utils import timezone
from apps.accounts.services import activation_url
from core.errors import DomainError
from core.http import (
    ENDPOINTS,
    authenticated_device,
    failure,
    input_data,
    invalid_request,
    sign_in_redirect,
    terms_redirect,
    wants_page,
    SIGN_IN_ERRORS,
)
from core.policy import OFFICE, membership_for
from core.runtime import decrypt_text
from core.tenancy import tenant_context


def firm_endpoint(name, methods=("GET",), admin=False):
    def decorate(fn):
        if name in ENDPOINTS:
            raise RuntimeError("Duplicate endpoint")
        ENDPOINTS[name] = {"name": name, "methods": list(methods), "scope": "firm", "admin": admin}

        @wraps(fn)
        def wrapped(request, *args, **kwargs):
            from apps.businesses.services import firm_staff

            if request.method not in methods:
                return JsonResponse({"error": "method_not_allowed"}, status=405)
            try:
                request.device = authenticated_device(request)
                request.staff = firm_staff(request.user, admin=admin)
                from core.audit_context import request_context

                with request_context(request, device=request.device):
                    response = fn(request, *args, **kwargs)
                if request.method in {"GET", "HEAD"}:
                    # Read again before the page leaves: the device revoked, or the person's staff status ended or
                    # narrowed, while it was put together; a change is ordered by the firm's own lock.
                    # The same firm and role, and the same clients
                    # with the same rights for a page that lists them.
                    request.device = authenticated_device(request)
                    fresh = firm_staff(request.user, admin=admin)
                    if (fresh.id, fresh.firm_id, fresh.role) != (
                        request.staff.id,
                        request.staff.firm_id,
                        request.staff.role,
                    ) or getattr(request, "_handled", None) not in (None, authority(_handled(request))):
                        raise DomainError("access_changed", ACCESS_CHANGED, 403)
                return response
            except (DomainError, Http404, ObjectDoesNotExist) as e:
                if isinstance(e, DomainError) and wants_page(request) and e.code in SIGN_IN_ERRORS:
                    return sign_in_redirect(request)
                if (
                    isinstance(e, DomainError)
                    and wants_page(request)
                    and e.code == "terms_acceptance_required"
                ):
                    return terms_redirect(request)
                return failure(e)
            except (ValueError, TypeError, KeyError, ValidationError) as e:
                return invalid_request(e)

        return wrapped

    return decorate


def own_space(firm_id):
    """The firm's own business, made with the office (bootstrap_office): the office's space, never one of its
    clients."""
    from apps.businesses.models import FirmEvent

    return (
        FirmEvent.objects.filter(firm_id=firm_id, action="office.bootstrapped")
        .values_list("subject", flat=True)
        .first()
    )


def client_summary(user, member, business, tasks_shown=5, previews=True):
    """What waits for the office at one client, read inside that client's tenant context with this member of staff's
    rights: open alerts, open tasks, reports waiting for a person, the client's deadlines, and whether the client's
    people activated the app. Counts only what this person may open. `previews`: each shown task's first words,
    for the office's page; the API gives titles only."""
    from apps.businesses.models import OfficeAlert
    from apps.businesses.services import visible_alerts
    from apps.messaging.models import Task
    from apps.messaging.services import shows_task
    from apps.notifications.models import Notification
    from apps.obligations.models import Obligation
    from apps.publishing.models import Submission

    now = timezone.now()
    rights = set(member.rights)
    alerts = visible_alerts(
        member, OfficeAlert.objects.filter(resolved_at__isnull=True).order_by("created_at")
    )
    tasks, task_count = [], 0
    if "messages" in rights:
        for task in (
            Task.objects.select_related("message", "message__document", "document")
            .defer("document__text_enc", "message__document__text_enc")
            .exclude(status__in=["answered", "closed"])
            .order_by("created_at")
            .iterator(chunk_size=50)
        ):
            if not shows_task(member, user, task):  # as the inbox shows it, and as core/digest.py counts it
                continue
            task_count += 1
            if len(tasks) < tasks_shown:
                text = (
                    decrypt_text(task.message.body_enc, "message", business.id, task.message_id)
                    if previews and task.message_id
                    else ""
                )
                tasks.append({"task": task, "text": text[:160]})
    deadlines = {"late": 0, "soon": 0, "office": 0}
    if "tasks" in rights:
        from apps.obligations.services import visible

        waiting = visible(rights, Obligation.objects.filter(status="open"))
        deadlines = {
            "late": waiting.filter(due_at__lt=now).count(),
            "soon": waiting.filter(due_at__gte=now, due_at__lt=now + timedelta(days=7)).count(),
            "office": visible(rights, Obligation.objects.filter(status="received")).count(),
        }
    submissions = Submission.objects.filter(deliverable__right__in=sorted(rights))
    publishing = {
        "ready": submissions.filter(status="ready").count(),
        "checking": submissions.filter(status__in=["received", "awaiting_ai"]).count(),
    }
    # The client's own people: activated means a live device that opens this business.
    people, pending, lapsed = access_state(business.id)
    unread = (
        Notification.objects.filter(recipient=user, channel="inapp", opened_at__isnull=True)
        .exclude(status="cancelled")
        .count()
    )
    # Documents asked for (obligations/document_requests.py): open, late, and answered for the office to close.
    from apps.obligations.document_requests import tally, waiting as asked

    requests = {"open": 0, "late": 0, "answered": 0}
    if "tasks" in rights:
        requests = {field.removeprefix("requests_"): number for field, number in tally(asked(), now).items()}
    # The office's files nobody at the client opened yet, soonest to leave first (apps/documents/unopened.py).
    from apps.documents.unopened import leaving_soon, listed

    unopened, unopened_count = listed(member)
    needs = len(alerts) + task_count + publishing["ready"] + deadlines["office"] + requests["answered"]
    return {
        "business": business,
        "alerts": alerts[:20],
        "alert_count": len(alerts),
        "tasks": tasks,
        "task_count": task_count,
        "deadlines": deadlines,
        "publishing": publishing,
        "people": people,
        "activated": sum(1 for p in people if p["activated"]),
        "pending": pending,
        "lapsed": lapsed,
        "requests": requests,
        "unread": unread,
        "needs": needs,
        "unopened": unopened,
        "unopened_count": unopened_count,
        "attention": bool(
            needs
            or deadlines["late"]
            or lapsed
            or requests["late"]
            or leaving_soon(unopened[0].days_left if unopened else None)
        ),
    }


def access_state(business_id, office=False):
    """Inside the business's tenant context: its people (the client's own, or everyone with `office`), whether each
    opens it on a live device, how many devices each has against the limit, and each person's newest link not used
    yet, split into those still valid and those expired."""
    from apps.accounts.services import DEVICE_LIMIT, device_counts
    from apps.businesses.models import Membership

    live = live_people()
    members = Membership.objects.filter(active=True).select_related("person").order_by("created_at")
    if not office:
        members = members.exclude(role__in=OFFICE)
    members = list(members)
    counts = device_counts(m.person_id for m in members)
    people = [
        {
            "member": m,
            "activated": m.person_id in live,
            "devices": counts.get(m.person_id, 0),
            "limit": DEVICE_LIMIT,
        }
        for m in members
    ]
    return (people, *waiting_links(business_id, live, office))


def live_people():
    """Inside the business's tenant context: the people who open it on a live device."""
    from apps.accounts.models import Device
    from apps.businesses.models import Membership

    return set(
        Device.objects.filter(
            revoked_at__isnull=True, person__in=Membership.objects.filter(active=True).values("person")
        ).values_list("person_id", flat=True)
    )


def waiting_links(business_id, live, office=False, now=None):
    """Each person's newest link not used yet, of the people not in `live`: (still valid, expired). The client's own
    people, or everyone with `office`. Invitations are not row-secured, hence the explicit filter."""
    from apps.accounts.models import Invitation

    now = now or timezone.now()
    links = Invitation.objects.filter(business_id=business_id).select_related("person").order_by("created_at")
    if not office:
        links = links.exclude(role__in=OFFICE)
    latest = {}
    for link in links:
        latest[link.person_id] = link  # each person's newest link
    waiting = [
        link
        for person_id, link in latest.items()
        if link.used_at is None and link.revoked_at is None and person_id not in live
    ]
    return [link for link in waiting if link.expires_at > now], [
        link for link in waiting if link.expires_at <= now
    ]


ACCESS_CHANGED = "Η πρόσβασή σας άλλαξε. Ανοίξτε ξανά τη σελίδα."  # as core/policy.still_holds


def authority(handled):
    """What a list of clients was built with: each client, and the role and rights there."""
    return {(str(business.id), member.role, tuple(sorted(member.rights))) for business, member in handled}


def handled_clients(request):
    """The clients this member of staff opens from this device, read in one go outside any client's space by the rules
    every client page applies (membership_for): their own active office memberships, an 'admin' one only while their
    firm role is admin, in active clients of their own firm.
    [(business, membership)] in name order, for up to 500 clients without entering any. A
    client whose access fails (revoked device, removed membership) is left out, never shown partially. Kept on the
    request for the check before the page leaves (firm_endpoint)."""
    handled = _handled(request)
    if not hasattr(request, "_handled"):
        request._handled = authority(handled)
    return handled


def _handled(request):
    from apps.businesses.models import Business, Membership
    from apps.businesses.services import name_order
    from core.tenancy import identity_context

    staff = request.staff
    with identity_context(request.user.pk):
        members = {
            m.business_id: m
            for m in Membership.unscoped.filter(person=request.user, active=True, role__in=OFFICE)
            if m.role != "admin" or staff.role == "admin"
        }
        businesses = list(Business.objects.filter(id__in=list(members), active=True, firm_id=staff.firm_id))
    return sorted(((b, members[b.id]) for b in businesses), key=lambda pair: name_order(pair[0].name))


def _client_rows(request):
    return client_rows(request.user, handled_clients(request), str(own_space(request.staff.firm_id)))


def client_rows(user, handled, own):
    """One row per client in `handled` ([(business, this person's membership)]): the numbers kept for this member of
    staff there (core/digest.py) and their new notices at each, read in two queries. A client never counted for them,
    or counted with other rights than they hold now, is counted first inside its own space. The office's start page,
    and the office's API for its assistant (core/office_api.py)."""
    from django.db.models import Count
    from apps.audit.services import lock_audit_chain
    from apps.businesses.models import OfficeDigest
    from apps.notifications.models import Notification
    from core.digest import refresh
    from core.tenancy import identity_context

    with identity_context(user.pk):
        digests = {d.business_id: d for d in OfficeDigest.unscoped.filter(person=user)}
        unread = dict(
            Notification.unscoped.filter(recipient=user, channel="inapp", opened_at__isnull=True)
            .exclude(status="cancelled")
            .values_list("business_id")
            .annotate(n=Count("id"))
        )
    rows = []
    for business, member in handled:
        digest = digests.get(business.id)
        if digest is None or sorted(set(digest.rights)) != sorted(set(member.rights)):
            with tenant_context(business.id, user.pk):
                lock_audit_chain()  # the lock every write holds: a change committing meanwhile keeps its numbers
                refresh()
                digest = OfficeDigest.objects.filter(person=user).first()
            if digest is None:  # their membership ended meanwhile
                continue
        needs = digest.alerts + digest.tasks + digest.ready + digest.office + digest.requests_answered
        unopened = _unopened(digest)
        rows.append(
            {
                "business": business,
                "own": str(business.id) == own,
                "alert_count": digest.alerts,
                "task_count": digest.tasks,
                "publishing": {"ready": digest.ready, "checking": digest.checking},
                "deadlines": {"late": digest.late, "soon": digest.soon, "office": digest.office},
                "requests": {
                    "open": digest.requests_open,
                    "late": digest.requests_late,
                    "answered": digest.requests_answered,
                },
                "activated": digest.activated,
                "pending": digest.pending,
                "lapsed": digest.lapsed,
                "unread": unread.get(business.id, 0),
                "needs": needs,
                "attention": bool(
                    needs or digest.late or digest.lapsed or digest.requests_late or unopened["unopened_soon"]
                ),
                "security": digest.security,
                **unopened,
            }
        )
    return rows


def _unopened(digest):
    """The office's files nobody at the client opened yet (apps/documents/unopened.py), the days left to the first to
    leave, and whether that is soon enough to need the office: for the office to call, never a message to the client.
    The days are counted at each reading, so a client comes to need attention as its first file nears its date."""
    from apps.documents.services import days_left
    from apps.documents.unopened import leaving_soon

    until = digest.unopened_until if digest.unopened else None
    days = days_left(until) if until else None
    return {
        "unopened": digest.unopened,
        "unopened_until": until,
        "unopened_days": days,
        "unopened_soon": leaving_soon(days),
    }


def _firm_page(request, template, section, **extra):
    """A firm-level page: the office's own menu, no client chosen."""
    from django.conf import settings

    return render(
        request,
        template,
        {
            "office_page": True,
            "staff": request.staff,
            "section": section,
            "office_admin": request.staff.role == "admin",
            "development": settings.MODE != "production",
            **extra,
        },
    )


@firm_endpoint("office_overview")
def office_overview(request):
    rows = _client_rows(request)
    if not wants_page(request):
        return JsonResponse(
            {
                "clients": [
                    {
                        "id": str(r["business"].id),
                        "name": r["business"].name,
                        "own": r["own"],
                        "alert_count": r["alert_count"],
                        "task_count": r["task_count"],
                        "deadlines": r["deadlines"],
                        "publishing": r["publishing"],
                        "activated": r["activated"],
                        "pending": r["pending"],
                        "lapsed": r["lapsed"],
                        "unread": r["unread"],
                        "unopened": r["unopened"],
                    }
                    for r in rows
                ]
            }
        )
    # Those who need something first, each group in name order: with hundreds of clients the work is at the top.
    clients = sorted((r for r in rows if not r["own"]), key=lambda r: not r["attention"])
    totals = {
        "alerts": sum(r["alert_count"] for r in clients),
        "tasks": sum(r["task_count"] for r in clients),
        "ready": sum(r["publishing"]["ready"] for r in clients),
        "late": sum(r["deadlines"]["late"] for r in clients),
        "soon": sum(r["deadlines"]["soon"] for r in clients),
        "waiting": sum(r["pending"] + r["lapsed"] for r in clients),
        "unopened": sum(r["unopened"] for r in clients),
    }
    return _firm_page(
        request,
        "office_overview.html",
        "office",
        rows=clients,
        own=next((r for r in rows if r["own"]), None),
        totals=totals,
        unread_count=sum(r["unread"] for r in rows),
    )


def _sent(business, invitation, token, actor):
    """The activation link by email to the invited person, once the invitation is committed
    (accounts.invitation_mail)."""
    from apps.accounts.invitation_mail import email_invitation

    return email_invitation(invitation, token, business, actor)


@firm_endpoint("office_provision", methods=("GET", "POST"), admin=True)
def office_provision(request):
    """GET: the new client form. POST: create the client, give every member of staff access to it, and send its owner
    the invitation email at once; the office keeps the link to hand over another way."""
    from apps.businesses.services import provision_business

    if request.method == "GET":
        return _firm_page(request, "office_new_client.html", "new_client")
    data = input_data(request)
    kads = data.get("kads", [])
    if isinstance(kads, str):
        kads = [k.strip() for k in kads.split(",") if k.strip()]
    business, invitation, token = provision_business(
        request.user, request.device, data["name"], data["afm"], data["owner_email"], kads
    )
    email = _sent(business, invitation, token, request.user)
    return JsonResponse(
        {
            "business_id": str(business.id),
            "invitation_id": str(invitation.id),
            "activation_url": activation_url(invitation, token),
            "email": email,
            "open": f"/b/{business.id}/office/",
            "message": "Ο πελάτης δημιουργήθηκε. " + email["message"],
        },
        status=201,
    )


@firm_endpoint("office_staff", methods=("GET", "POST"), admin=True)
def office_staff(request):
    from apps.businesses.models import Business, FirmStaff
    from apps.businesses.services import add_staff, give_every_client

    if request.method == "POST":
        data = input_data(request)
        # One transaction, under the firm lock to the last client: a failure midway left the member of staff, some
        # clients and a link whose secret was never shown, and the form could not be sent again.
        with transaction.atomic():
            staff = add_staff(request.user, data["email"], data.get("role", "staff"), device=request.device)
            given, invitation, token = give_every_client(
                request.user,
                staff.id,
                device=request.device,
                payroll=data.get("payroll") in (True, "true", "1", "on"),
            )
        body = {
            "staff_id": str(staff.id),
            "role": staff.role,
            "clients": given,
            "message": f"Προστέθηκε στο προσωπικό, με πρόσβαση σε {given} πελάτες.",
        }
        if invitation:
            with tenant_context(invitation.business_id):
                business = Business.objects.get(id=invitation.business_id)
            body["activation_url"] = activation_url(invitation, token)
            body["email"] = _sent(business, invitation, token, request.user)
            body["message"] += " " + body["email"]["message"]
        return JsonResponse(body, status=201)
    rows = list(
        FirmStaff.objects.filter(firm=request.staff.firm).select_related("person").order_by("created_at")
    )
    if wants_page(request):
        # Each person's live devices, to lock a lost one.
        from apps.accounts.models import Device

        devices = {}
        for item in Device.objects.filter(
            person_id__in=[r.person_id for r in rows], revoked_at__isnull=True
        ).order_by("created_at"):
            devices.setdefault(item.person_id, []).append(item)
        for row in rows:
            row.devices = devices.get(row.person_id, [])
        return _firm_page(
            request, "office_staff.html", "staff_page", team=rows, this_device=request.device.id
        )
    return JsonResponse(
        {
            "staff": [
                {"id": str(s.id), "email": s.person.email, "role": s.role, "active": s.active} for s in rows
            ]
        }
    )


@firm_endpoint("office_staff_deactivate", methods=("POST",), admin=True)
def office_staff_deactivate(request, staff_id):
    from apps.businesses.services import deactivate_staff

    deactivate_staff(request.user, staff_id, device=request.device)
    return JsonResponse({"deactivated": True, "redirect": "/office/staff/", "message": "Απενεργοποιήθηκε."})


@firm_endpoint("office_staff_device_lock", methods=("POST",), admin=True)
def office_staff_device_lock(request, staff_id, device_id):
    from apps.businesses.services import lock_staff_device

    lock_staff_device(request.user, staff_id, device_id, device=request.device)
    own = str(request.device.id) == str(device_id)
    return JsonResponse(
        {"locked": True, "redirect": "/" if own else "/office/staff/", "message": "Η συσκευή κλειδώθηκε."}
    )


@firm_endpoint("office_staff_reinstate", methods=("POST",), admin=True)
def office_staff_reinstate(request, staff_id):
    from apps.businesses.services import reinstate_staff

    data = input_data(request)
    staff = reinstate_staff(request.user, staff_id, data.get("role") or None, device=request.device)
    return JsonResponse(
        {"reinstated": True, "role": staff.role, "redirect": "/office/staff/", "message": "Επανήλθε."}
    )


@firm_endpoint("office_assign", methods=("POST",), admin=True)
def office_assign(request):
    from apps.businesses.models import Business
    from apps.businesses.services import assign_staff, unassign_staff

    data = input_data(request)

    # the client's page, once found
    def page():
        return f"/b/{uuid.UUID(str(data['business_id']))}/office/access/#staff-access"

    if data.get("revoke") in (True, "true"):
        unassign_staff(request.user, data["staff_id"], data["business_id"], device=request.device)
        return JsonResponse({"assigned": False, "redirect": page(), "message": "Η πρόσβαση αφαιρέθηκε."})
    rights = data.get("rights", [])
    if isinstance(rights, str):
        rights = (
            json.loads(rights)
            if rights.startswith("[")
            else [r.strip() for r in rights.split(",") if r.strip()]
        )
    if not rights:
        raise DomainError("rights_required", "Επιλέξτε τουλάχιστον ένα δικαίωμα, ή πατήστε «Αφαίρεση».")
    from apps.businesses.services import access_seen

    seen = data.get("seen")
    member, invitation, token = assign_staff(
        request.user,
        data["staff_id"],
        data["business_id"],
        rights,
        device=request.device,
        seen=seen if isinstance(seen, str) else None,
    )
    # `seen`: where the page stays (a link is shown), its form holds from now on what was just saved (static/app.js).
    body = {
        "assigned": True,
        "membership_id": str(member.id),
        "message": "Αποθηκεύτηκε.",
        "seen": access_seen(member),
    }
    if invitation:  # its link is shown on the page, so the page stays
        with tenant_context(invitation.business_id):
            business = Business.objects.get(id=invitation.business_id)
        body["activation_url"] = activation_url(invitation, token)
        body["email"] = _sent(business, invitation, token, request.user)
    else:
        body["redirect"] = page()
    return JsonResponse(body, status=201)


COMPOSED_NOTICE = "Έχετε νέο μήνυμα από το γραφείο. Διαβάστε το στον χώρο σας."
# Clients per request: the page sends a longer list in groups of this many, one after the other, and shows how far it
# got. Each client is its own transaction with every check of its page, about 30 queries: 500 in one request would
# hold one of the server's two web workers past its 60 seconds.
COMPOSE_GROUP = 25


@firm_endpoint("office_settings", methods=("GET", "POST"))
def office_settings(request):
    """«Ρυθμίσεις γραφείου»: the reminders a new deadline gets. Every member of staff reads them; the office's
    administrators change them, for the deadlines added from then on: each deadline keeps those it was given."""
    from apps.businesses.models import Firm, FirmEvent
    from apps.businesses.services import firm_admin_locked
    from apps.obligations.services import reminder_days

    if request.method == "POST":
        # A missing field leaves them as they are; the form always sends it, so an empty one still means none.
        data = input_data(request)
        days = reminder_days(data["reminders"]) if "reminders" in data else None
        with transaction.atomic():
            admin = firm_admin_locked(
                request.user, device=request.device
            )  # the firm row first, then the checks again
            if days is None:
                days = Firm.objects.get(id=admin.firm_id).reminder_days
            else:
                Firm.objects.filter(id=admin.firm_id).update(reminder_days=days)
                FirmEvent.objects.create(
                    firm_id=admin.firm_id,
                    actor=request.user,
                    action="reminders.changed",
                    subject=",".join(str(day) for day in days) or "-",
                )
        said = ", ".join(str(day) for day in days)
        return JsonResponse(
            {
                "reminders": days,
                "redirect": "/office/settings/",
                "message": f"Οι νέες προθεσμίες θα υπενθυμίζονται {said} ημέρες πριν."
                if days
                else "Οι νέες προθεσμίες δεν θα υπενθυμίζονται.",
            }
        )
    firm = Firm.objects.get(id=request.staff.firm_id)
    extra = {}
    if (
        request.staff.role == "admin"
    ):  # the keys of the office's automations and agent: its administrators only
        from apps.businesses.assistant import DEFAULT_LIFETIME, LIFETIMES, SCOPES, UNTICKED, assistant_of
        from apps.businesses.models import OfficeKey

        now = timezone.now()
        keys = [
            {
                "key": key,
                "scopes": [SCOPES.get(scope, scope) for scope in key.scopes],
                "state": "revoked" if key.revoked_at else "expired" if key.expires_at <= now else "live",
            }
            for key in OfficeKey.objects.filter(firm_id=firm.id)
            .select_related("created_by")
            .order_by("-created_at")[:50]
        ]
        extra = {
            "keys": keys,
            "scopes": list(SCOPES.items()),
            "unticked": UNTICKED,
            "lifetimes": LIFETIMES,
            "default_lifetime": DEFAULT_LIFETIME,
            "assistant": assistant_of(firm.id),
        }
    return _firm_page(request, "office_settings.html", "settings", reminders=firm.reminder_days, **extra)


@firm_endpoint("office_keys", methods=("POST",), admin=True)
def office_keys(request):
    """A key for the office's automations and agent (apps/businesses/assistant.py): its secret is
    in this answer only, shown once on the page to copy, and never kept."""
    from apps.businesses.assistant import DEFAULT_LIFETIME, issue_key

    data = input_data(request)
    key, secret, given = issue_key(
        request.user,
        request.device,
        data.get("name"),
        data.get("scopes") or [],
        data.get("days") or DEFAULT_LIFETIME,
        data.get("networks") or "",
        reference=data.get("client_reference") or "",
    )
    message = "Το κλειδί φτιάχτηκε. Αντιγράψτε το τώρα: δεν θα ξαναφανεί."
    if given:
        message += f" Ο βοηθός γραφείου πήρε πρόσβαση σε {given} {'πελάτη' if given == 1 else 'πελάτες'}."
    return JsonResponse({"key_id": str(key.id), "secret": secret, "message": message}, status=201)


@firm_endpoint("office_key_revoke", methods=("POST",), admin=True)
def office_key_revoke(request, key_id):
    from apps.businesses.assistant import revoke_key

    revoke_key(request.user, request.device, key_id)
    return JsonResponse(
        {"revoked": True, "redirect": "/office/settings/", "message": "Το κλειδί ανακλήθηκε."}
    )


CHOSEN_CLIENT = "Πελάτης που επιλέξατε"
NOT_YOURS_NOW = "η πρόσβασή σας σε αυτόν άλλαξε· ανοίξτε ξανά τη σελίδα"


@firm_endpoint("office_compose", methods=("GET", "POST"))
def office_compose(request):
    """One deadline or one message to several clients at once. Each is added inside that client's own space with this
    person's rights there, exactly as from the client's page, and the client is told; a client where that is not
    possible now (read-only, no right) is named back and gets nothing. Payments are not sent this way: each client's
    code differs."""
    from apps.audit.services import lock_audit_chain
    from apps.businesses.services import office_businesses
    from apps.messaging.services import post_message
    from apps.businesses.models import Firm
    from apps.obligations.services import create_obligation, due_from, refuse_past, reminder_days
    from core.digest import refresh_after_change as refresh_digest
    from core.policy import check_write
    from core.validation import text

    own = str(own_space(request.staff.firm_id))
    if request.method == "GET":  # as «Όλοι οι πελάτες» lists them: those this person opens from this device
        return _firm_page(
            request,
            "office_compose.html",
            "compose",
            group=COMPOSE_GROUP,
            reminders=Firm.objects.get(id=request.staff.firm_id).reminder_days,
            clients=[b for b, _member in handled_clients(request) if str(b.id) != own],
        )
    data = input_data(request)
    kind = data.get("kind")
    if kind not in ("deadline", "message"):
        raise DomainError("invalid_kind", "Διαλέξτε προθεσμία ή μήνυμα.")
    chosen = data.get("clients") or []
    chosen = [chosen] if isinstance(chosen, str) else chosen if isinstance(chosen, list) else []
    chosen = {c for c in chosen if isinstance(c, str)}
    if len(chosen) > COMPOSE_GROUP:
        raise DomainError(
            "too_many_clients",
            f"Έως {COMPOSE_GROUP} πελάτες ανά αποστολή· η σελίδα στέλνει τους υπόλοιπους σε ομάδες.",
            413,
        )
    if not chosen:
        raise DomainError("clients_required", "Διαλέξτε τουλάχιστον έναν πελάτη.")
    mine = {str(b.id): b for b in office_businesses(request.user) if str(b.id) != own}
    targets = [b for key, b in mine.items() if key in chosen]
    # Every client chosen is answered for: one this person no longer handles (their place there ended after the page
    # was opened) was left out of the answer, which then read as a send to everyone chosen. Named in general words
    # only: the answer never says whether such a client exists.
    unreachable = [
        {
            "id": key if re.fullmatch(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", key) else "",
            "name": CHOSEN_CLIENT,
            "reason": NOT_YOURS_NOW,
        }
        for key in sorted(chosen - set(mine))
    ]
    # The page's name for this send (static/app.js): a group sent again after its answer was lost is answered with what
    # the first one made at each client, never a second deadline or message.
    key = data.get("send_key") or ""
    if (
        not isinstance(key, str)
        or key
        and not re.fullmatch(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", key)
    ):
        raise DomainError("invalid_key")
    reference = f"compose:{key}" if key else ""
    # The form is checked once, before any client gets anything; a date already past is refused again at each client,
    # after its earlier answer is looked up: the moment can pass while the group waits, and a group sent
    # again after its answer was lost is answered with what the first one made.
    if kind == "deadline":
        due = due_from(data)
        if not key:
            refuse_past(due)  # one already past is refused
        title = text(data.get("title") or "", 180).strip()
        action = text(data.get("action_text") or "", 1000).strip()
        if not title or not action:
            raise DomainError("action_text_required", "Γράψτε τίτλο και τι πρέπει να κάνει ο πελάτης.")
        fields = {
            "title": title,
            "action_text": action,
            **{key: data[key] for key in ("due_date", "due_at") if data.get(key)},
        }
        if data.get("reminders") not in (None, ""):
            fields["reminders"] = reminder_days(data["reminders"])
    else:
        body = text(data.get("body") or "", 30000, "message_empty_or_too_long")
        if not body.strip():
            raise DomainError("message_empty_or_too_long", "Γράψτε το μήνυμα.")
    sent, skipped = [], unreachable
    for business in targets:
        try:
            with tenant_context(business.id, request.user.pk):
                lock_audit_chain()  # lock order rule: the audit chain first (see core/http.py)
                # Read again under the lock, as every write does (core/http.py): a revocation of this device that
                # committed while the send waited for this client wins.
                request.device = authenticated_device(request)
                member = membership_for(
                    request.user, "tasks" if kind == "deadline" else "messages", office=True
                )
                check_write()
                if kind == "deadline":
                    create_obligation(fields, request.user, member.rights, key=reference, future_only=True)
                else:
                    post_message(request.user, body, client_reference=reference, notice=COMPOSED_NOTICE)
                refresh_digest()  # the office's numbers for this client, as after any change from its own page
            sent.append(business)
        except (DomainError, Http404, ObjectDoesNotExist) as e:
            reason = e.message if isinstance(e, DomainError) and e.message != e.code else "δεν έχετε πρόσβαση"
            skipped.append({"id": str(business.id), "name": business.name, "reason": reason})
    what = "Η προθεσμία" if kind == "deadline" else "Το μήνυμα"
    message = (
        f"{what} στάλθηκε σε {len(sent)} {'πελάτη' if len(sent) == 1 else 'πελάτες'}."
        if sent
        else f"{what} δεν στάλθηκε."
    )
    if skipped:
        message += " Δεν στάλθηκε σε: " + "; ".join(f"{s['name']} ({s['reason']})" for s in skipped) + "."
    return JsonResponse(
        {
            "sent": len(sent),
            "sent_ids": [str(b.id) for b in sent],
            "skipped": skipped,
            "message": message,
            **({"redirect": "/office/send/"} if sent else {}),
        },
        status=201 if sent else 409,
    )
