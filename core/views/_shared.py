"""Shared page helpers, public routes, and dynamic monkeypatch-safe view delegates."""

import sys
from apps.businesses.models import Business
from apps.businesses.models import Membership
from apps.notifications.models import Notification
from core.errors import DomainError
from core.http import authenticated_device
from core.http import terms_redirect
from core.policy import OFFICE
from core.tenancy import identity_context
from django.conf import settings
from django.db.models import Q
from django.http import HttpResponse
from django.http import JsonResponse
from django.shortcuts import redirect
from django.shortcuts import render
from django.views.decorators.csrf import ensure_csrf_cookie


def _views():
    """Return the core.views package so test monkeypatches on core.views apply across submodules."""
    return sys.modules["core.views"]


def input_data(request):
    """Delegate to core.views.input_data so test monkeypatches on core.views apply to every submodule."""
    return _views().input_data(request)


def respond(request, data, path=None, status=200, message="Αποθηκεύτηκε."):
    """`message` is shown after the page reloads (app.js keeps it across the redirect)."""
    if path and "application/json" not in request.headers.get("Accept", ""):
        return redirect(path)
    return JsonResponse({**data, "message": message, **({"redirect": path} if path else {})}, status=status)


def context(request, business_id, section, shows=None, **extra):
    unread = Notification.objects.filter(
        recipient=request.user, channel="inapp", opened_at__isnull=True
    ).exclude(status="cancelled")  # a settled subject needs no reading
    count = unread.count()
    if count and request.method == "GET":
        # The page a notice points to, reached by any route, reads it: a reply read in the conversation or an approval
        # decided on its page no longer reads as new (the dummy run left nine "new" after each was dealt with). A page
        # that shows only some of what its address covers names the addresses it shows (`shows`): an older page of the
        # conversation read the notices of new replies it never showed.
        here = (
            unread.filter(path__in=shows)
            if shows is not None
            else unread.filter(
                Q(path=request.path)
                | Q(path__startswith=request.path + "#")
                | Q(path__startswith=request.path + "?day=")  # the first page's calendar at a day (agenda.py)
            )
        )
        if here.exists():
            from apps.notifications.services import opened

            _views().lock_audit_chain()  # lock order rule: a write takes the audit chain first (see core/http.py)
            opened(here)
            count = unread.count()  # again, under the lock: a notice made meanwhile left the badge at -1
    office = request.membership.role in OFFICE
    return {
        "business": Business.objects.get(id=business_id),
        "membership": request.membership,
        "is_office": office,
        "office_admin": office and request.membership.role == "admin",
        # The office on one of the client's own pages sees a band saying so.
        "client_view": office and section in CLIENT_SECTIONS,
        "section": section,
        "development": settings.MODE != "production",
        "webpush_public_key": settings.WEBPUSH_PUBLIC_KEY,
        "unread_count": count,
        **extra,
    }


# The client's own pages, as the client sees them; the office reaches them under «Τι βλέπει ο πελάτης».
CLIENT_SECTIONS = {"today", "numbers", "documents", "bank", "voice", "updates", "business", "notifications"}


def _sign_in_page(request):
    """The sign-in page's context. `app_only`: a browser on Windows where the app is offered; without a device key it
    is told to open the app (accounts.services.app_only_here)."""
    from apps.accounts.services import app_only_here

    return {"section": "login", "app_only": app_only_here(request)}


@ensure_csrf_cookie
def home(request):
    try:
        device = authenticated_device(request)
    except DomainError as e:
        if e.code == "terms_acceptance_required":
            return terms_redirect(request)
        return _views().render(request, "login.html", _sign_in_page(request))
    # The office starts on its own page, every client and what waits in each: it landed on a
    # client's Σήμερα, which looks like the client's own app. Before anything is read per client: a member of staff
    # handles up to 500 of them.
    from apps.businesses.models import FirmStaff

    if FirmStaff.objects.filter(person=request.user, active=True).exists():
        return redirect("/office/")
    businesses, memberships = _chooser(request.user, device)
    if len(businesses) == 1:
        return redirect(f"/b/{businesses[0].id}/")
    response = _views().render(
        request,
        "business_list.html",
        {"businesses": businesses, "is_office": any(r in OFFICE for r in memberships.values())},
    )
    # Read again before the names and AFMs leave: the device locked, a membership or this device's access to one of
    # them removed while the list was put together. Changed, the person is sent to the list as it is now.
    try:
        again, _ = _chooser(request.user, authenticated_device(request))
    except DomainError:
        return _views().render(request, "login.html", _sign_in_page(request))
    if [b.id for b in again] != [b.id for b in businesses]:
        return redirect("/")
    return response


def _chooser(user, device):
    """The businesses the chooser lists for this person on this device, and their memberships' roles."""
    with identity_context(user.pk):
        memberships = dict(
            Membership.unscoped.filter(person=user, active=True).values_list("business_id", "role")
        )
        # An office membership opens nothing without current staff status, and current staff went to their own page
        # above.
        businesses = [
            b
            for b in Business.objects.filter(id__in=memberships, active=True).order_by("name", "afm")
            if memberships[b.id] not in OFFICE
        ]
    return businesses, memberships  # a device opens what its person may open


def health(request):
    return JsonResponse({"status": "ok", "service": "techmerion-one"})


def health_status(request):
    """For a check from outside: 200 {"status":"ok"} while the database answers, the sweep
    and the operations report ran lately, that report raised no alert and the last backup is recent; 503
    {"status":"degraded"} otherwise. Public, and it says nothing else: why is in the server's log and in ops_report."""
    if request.method not in {"GET", "HEAD"}:
        return JsonResponse({"error": "method_not_allowed"}, status=405)
    from core.heartbeat import status_ok

    well = status_ok()
    response = JsonResponse({"status": "ok" if well else "degraded"}, status=200 if well else 503)
    response["Cache-Control"] = "no-store"
    return response


def security_page(request):
    """Public, like the privacy page: what we do to keep the data safe and what we never ask for."""
    return render(request, "security.html", {})


def _uuid_or_none(value):
    import uuid

    try:
        return uuid.UUID(str(value)) if value else None
    except ValueError:
        return None


MAX_FILES_PER_SEND = 10  # photos of a multi-page document arrive together


def push_worker(request):
    response = HttpResponse(
        (settings.BASE_DIR / "static/push-worker.js").read_text(), content_type="application/javascript"
    )
    response["Service-Worker-Allowed"] = "/"
    return response
