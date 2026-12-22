from django.conf import settings
from django.http import JsonResponse
from django.shortcuts import render
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_POST
from django.core.exceptions import ValidationError
from core.http import OLD_BINDING_COOKIE, input_data, failure, log_invalid, set_device_binding
from core.errors import DomainError
from . import services


def _refused(request, outcome):
    """One line for the security log (core/security_log.py): a sign-in or an activation that was refused, by the code
    of its answer. A missing device key cookie is told from one that opens no device; a rate limit wrote its own."""
    from core.security_log import ids_of, security_event

    if outcome == "rate_limited":
        return
    if outcome == "device_not_approved":
        outcome = (
            "device_key_refused" if request.COOKIES.get(services.DEVICE_KEY_COOKIE) else "device_key_missing"
        )
    name = getattr(getattr(request, "resolver_match", None), "url_name", "") or ""
    security_event(
        request,
        # login_pin, and device_state: the sign-in page's question about the key a sign-in would send
        "sign_in_refused" if name.startswith(("login", "device")) else "activation_refused",
        outcome,
        **ids_of(request),
    )


def auth_result(request, handler):
    if not request.session.session_key:
        # Saved before the handler's transaction: a refusal rolled the new session row back, and the browser got an
        # HTML 400 (SessionInterrupted) instead of the reason.
        request.session.create()
    try:
        result = handler(input_data(request))
        response = JsonResponse(result)
        device_key = getattr(request, "_new_device_key", None)
        if device_key:  # only the sign-in routes need it; about 13 months, renewed at every sign-in
            response.set_cookie(
                services.DEVICE_KEY_COOKIE,
                device_key,
                secure=settings.SESSION_COOKIE_SECURE,
                httponly=True,
                samesite="Lax",
                max_age=400 * 24 * 3600,
                path="/auth/",
            )
        binding = getattr(request, "_new_device_binding", None)
        if binding:
            set_device_binding(response, binding)
        return response
    except DomainError as e:
        _refused(request, e.code)
        return failure(e)
    except (ValueError, KeyError, TypeError, ValidationError) as e:
        log_invalid(e)  # as every other view's 400 (core/http.py): its type and frames, never its message
        _refused(request, "invalid_auth_request")
        return JsonResponse({"error": "invalid_auth_request"}, status=400)
    except Exception as e:
        # A mistake in the code: logged as every other view's 400 (its type and frames), and nothing is signed in.
        log_invalid(e)
        _refused(request, "authentication_failed")
        return JsonResponse({"error": "authentication_failed"}, status=400)


@ensure_csrf_cookie
def activation_page(request, invitation_id):
    from .invitation_mail import windows_app_available

    return render(
        request,
        "activation.html",
        {
            "invitation_id": str(invitation_id),
            "terms_version": services.TERMS_VERSION,
            "windows_app": windows_app_available(),
            # A browser on Windows, where the app is offered: the page shows the app's two steps and no form of its
            # own (services.app_only_here).
            "app_only": services.app_only_here(request),
        },
    )


def windows_app(request):
    """The Windows app's signed package, which Windows installs, for the activation page's «Λήψη της εφαρμογής για
    Windows» (settings.WINDOWS_APP_FILE). Public, like the page: it holds no secret, and it opens only this site."""
    from django.http import FileResponse, Http404
    from .invitation_mail import windows_app_available

    if request.method not in {"GET", "HEAD"} or not windows_app_available():
        raise Http404
    return FileResponse(
        open(settings.WINDOWS_APP_FILE, "rb"),
        as_attachment=True,
        filename="TechmerionOne.msix",
        content_type="application/msix",
    )


def _next_path(value):
    """Back to the business page that sent the person here, or the office's own page; never
    another site. The same paths as static/auth.js takes after a sign-in."""
    import re

    # With the plain query core.http.return_path keeps.
    return (
        value
        if re.fullmatch(
            r"(/b/[0-9a-f-]{36}|/office)/[A-Za-z0-9_/.-]*(\?[A-Za-z0-9_.:=&%~-]{1,1200})?", value or ""
        )
        and ".." not in value.split("?")[0]
        else "/"
    )  # in the question it is words


@ensure_csrf_cookie
def terms_page(request):
    from core.http import authenticated_device

    try:
        authenticated_device(request, terms=False)
        must_accept = request.user.terms_version != services.TERMS_VERSION
    except DomainError:
        must_accept = False
    return render(
        request,
        "terms.html",
        {
            "terms_version": services.TERMS_VERSION,
            "must_accept": must_accept,
            "relay_on": settings.RELAY_PURGE,
            "next": _next_path(request.GET.get("next", "")),
        },
    )


@require_POST
def accept_terms(request):
    from django.shortcuts import redirect
    from core.http import authenticated_device

    try:
        authenticated_device(request, terms=False)
        services.accept_terms(request, request.POST.get("version", ""))
    except DomainError as e:
        return failure(e)
    return redirect(_next_path(request.POST.get("next", "")))


def privacy_page(request):
    # relay_on: the page says what the server keeps today, by the switch the sweep reads (RELAY_PURGE).
    # backup_keep: and how long its backups stay, by the three numbers the server is set to (None: no period).
    return render(
        request,
        "privacy.html",
        {
            "terms_version": services.TERMS_VERSION,
            "relay_on": settings.RELAY_PURGE,
            "backup_keep": settings.BACKUP_KEEP,
        },
    )


@require_POST
def start(request):
    def start(d):
        step = services.begin_activation(request, d["invitation_id"], d["token"], d.get("terms_version", ""))
        # known_device: this browser already is the person's device, signed in, and needs no new PIN
        # (finish_activation).
        return {"activation_id": str(step.id), "known_device": bool(getattr(step, "known_device", False))}

    return auth_result(request, start)


@require_POST
def activation_pin(request):
    return auth_result(
        request,
        lambda d: {
            "device_id": str(
                services.finish_activation(
                    request, d["activation_id"], d.get("pin"), d.get("repeat"), d.get("label", "Υπολογιστής")
                ).id
            ),
            "redirect": "/",
        },
    )


def device_state(request):
    """For the sign-in page: whether this browser holds the key of a working device. The key travels to /auth/ only, so
    the page cannot be told when it is made; its script asks here. Without a working key there is no PIN to ask for:
    the page says how the device is activated instead. It reads and changes nothing.
    Nothing else can tell the page: the Windows app keeps no cookie but the device key between starts, and the page keeps nothing in the browser. The edge counts this request with the
    sign-ins of its address; refused there, the page keeps its PIN field.

    The security log (OPS-09): no key at all is a page view and leaves no line. A key that opens no working device (a
    locked device's, or one made up) is a refused key: its holder is shown no PIN field and may never try a sign-in,
    so the line the sign-in would have written is written here, once for each time the page asks."""
    from django.http import HttpResponseNotAllowed

    if request.method not in {"GET", "HEAD"}:
        return HttpResponseNotAllowed(["GET", "HEAD"])
    try:
        services.pinned_device(request)
        activated = True
    except DomainError as refusal:
        activated = False
        if request.COOKIES.get(services.DEVICE_KEY_COOKIE):
            _refused(request, refusal.code)
    response = JsonResponse({"activated": activated})
    response["Cache-Control"] = "no-store"
    return response


@require_POST
def login_pin(request):
    return auth_result(
        request, lambda d: {"device_id": str(services.sign_in(request, d.get("pin")).id), "redirect": "/"}
    )


@require_POST
def logout(request):
    from django.contrib.auth import logout as end

    end(request)
    response = JsonResponse({"redirect": "/", "message": "Αποσυνδεθήκατε."})
    for name in {settings.DEVICE_BINDING_COOKIE, OLD_BINDING_COOKIE}:
        response.delete_cookie(name)
    response["Clear-Site-Data"] = '"cache"'
    return response
