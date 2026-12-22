"""One explicit registry for product endpoints, authorization and the isolation test matrix."""

from contextlib import contextmanager
from functools import wraps
from django.http import JsonResponse, Http404
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.utils import timezone
from apps.accounts.models import Device, ServiceCredential
from .client import from_private_network
from .crypto import token_digest
from .errors import DomainError
from .policy import membership_for, check_write, still_holds
from .tenancy import tenant_context
from .validation import json_object

ENDPOINTS = {}


def input_data(request):
    if request.content_type == "application/json":
        return json_object(request.body)
    # A repeated field (a group of checkboxes) arrives as a list; everything else as one value.
    return {key: values if len(values) > 1 else values[0] for key, values in request.POST.lists()}


OLD_BINDING_COOKIE = "device_binding"


def set_device_binding(response, binding):
    """The cookie that ties a session to its device (accounts.services.bind_session): HttpOnly, for the whole site,
    named __Host- in production (settings.DEVICE_BINDING_COOKIE)."""
    from django.conf import settings

    response.set_cookie(
        settings.DEVICE_BINDING_COOKIE,
        binding,
        secure=settings.SESSION_COOKIE_SECURE,
        httponly=True,
        samesite="Lax",
        max_age=settings.SESSION_COOKIE_AGE,
        path="/",
    )


# Said instead of the code to a person whose page outlived its sign-in.
SIGN_IN_AGAIN = "Η σύνδεσή σας έληξε για ασφάλεια. Ανανεώστε τη σελίδα και συνδεθείτε ξανά."


def authenticated_device(request, terms=True):
    """`terms=False` only for reading and accepting the terms themselves."""
    from django.conf import settings

    if not request.user.is_authenticated or not request.user.is_active:
        raise DomainError("login_required", "Παρακαλούμε συνδεθείτε.", 401)
    did = request.session.get("device_id")
    if not did:
        raise DomainError("device_activation_required", "Ενεργοποιήστε αυτή τη συσκευή.", 401)
    token = request.COOKIES.get(settings.DEVICE_BINDING_COOKIE, "")
    # A session bound before the cookie took its __Host- name sends the old one: read once, and the answer
    # moves it (core.middleware.DeviceBindingMove). Not needed once those sessions ended (12 hours after the release).
    old = "" if token else request.COOKIES.get(OLD_BINDING_COOKIE, "")
    token = token or old
    supplied = token_digest(settings.TOKEN_PEPPER, token, "device-binding")
    import hmac

    if not token or not hmac.compare_digest(supplied, request.session.get("device_binding_hash", "")):
        _session_refused(request, "device_binding_failed", did)
        raise DomainError("device_binding_failed", SIGN_IN_AGAIN, 401)
    device = Device.objects.filter(id=did, person=request.user, revoked_at__isnull=True).first()
    if not device:
        _session_refused(request, "device_revoked", did)
        request.session.flush()
        raise DomainError(
            "device_revoked",
            "Αυτή η συσκευή κλειδώθηκε. Συνδεθείτε από άλλη συσκευή σας ή ζητήστε "
            "νέο σύνδεσμο από το γραφείο.",
            401,
        )
    if (
        device.confirmed_at is None
    ):  # its first use: its link no longer starts over (accounts.services._never_used)
        Device.objects.filter(id=device.id, confirmed_at__isnull=True).update(confirmed_at=timezone.now())
    if request.session.get("device_proved_at", 0) < timezone.now().timestamp() - 43200:
        request.session.flush()
        raise DomainError("device_session_expired", SIGN_IN_AGAIN, 401)
    if old and settings.DEVICE_BINDING_COOKIE != OLD_BINDING_COOKIE:
        request.moved_device_binding = old
    from apps.accounts.services import TERMS_VERSION

    if terms and request.user.terms_version != TERMS_VERSION:
        raise DomainError(
            "terms_acceptance_required",
            "Οι όροι χρήσης άλλαξαν. Διαβάστε τους και πατήστε «Αποδέχομαι».",
            403,
        )
    return device


def _session_refused(request, outcome, device_id):
    """For the security log (core/security_log.py): a session used without its device's binding cookie (a copied
    session), or one whose device was locked. The device's id is the session's own, kept by the server."""
    import uuid
    from .security_log import security_event

    try:
        device_id = uuid.UUID(str(device_id))
    except ValueError:
        device_id = None
    security_event(request, "session_refused", outcome, person=request.user.pk, device=device_id)


def wants_page(request):
    return request.method in {"GET", "HEAD"} and "application/json" not in request.headers.get("Accept", "")


# Errors that mean "no usable session": signing in again fixes them. Anything else (for example a device that
# is signed in but not activated for this business) must not bounce through the home page, which would loop.
SIGN_IN_ERRORS = {
    "login_required",
    "device_activation_required",
    "device_binding_failed",
    "device_revoked",
    "device_session_expired",
}


# The few fields of a page's address that come back with it after signing in or accepting the terms, each checked by
# what it holds. Percent-encoded, the return paths' own checks take them (static/auth.js nextPath,
# accounts.views._next_path).
PLAIN = r"[A-Za-z0-9_.:-]{1,200}"
RETURN_FIELDS = {
    "ref": r"[^\x00-\x1f\x7f]{1,200}",
    "before": PLAIN,
    "at": PLAIN,
    "from": PLAIN,
    "category": PLAIN,
    "year": r"[0-9]{4}",
    "all": r"1",
    "kind": r"[a-z_]{1,40}",
    # The first page's calendar: a notice's link names its day (`?day=2026-12-18#calendar`), and a reminder opened
    # signed out came back to the first page without it.
    "day": r"[0-9]{4}-[0-9]{2}-[0-9]{2}",
    "month": r"[0-9]{4}-[0-9]{2}",
}


def return_path(request):
    """The deep link to come back to: its path, and of its query only RETURN_FIELDS, each as its kind allows."""
    import re
    from urllib.parse import quote, urlencode

    kept = [
        (name, request.GET[name])
        for name, allowed in RETURN_FIELDS.items()
        if re.fullmatch(allowed, request.GET.get(name, ""))
    ]
    return request.path + ("?" + urlencode(kept, quote_via=quote) if kept else "")


def sign_in_redirect(request):
    """A browser opening a deep link without a usable session gets the sign-in page, then comes back."""
    from urllib.parse import urlencode
    from django.http import HttpResponseRedirect

    return HttpResponseRedirect("/?" + urlencode({"next": return_path(request)}))


def terms_redirect(request):
    """Signed in, but the current terms are not accepted yet: read them, accept, and come back."""
    from urllib.parse import urlencode
    from django.http import HttpResponseRedirect

    return HttpResponseRedirect("/terms/?" + urlencode({"next": return_path(request)}))


CSRF_REFUSED = (
    "Το αίτημα δεν έγινε δεκτό και τίποτα δεν άλλαξε. Συνήθως η σελίδα έμεινε ανοιχτή πολλή ώρα ή συνδεθήκατε ξανά "
    "από άλλη καρτέλα. Ανοίξτε ξανά τη σελίδα και δοκιμάστε πάλι."
)


def csrf_refused(request, reason=""):
    """settings.CSRF_FAILURE_VIEW. A form the CSRF check refused: words and a way back, not Django's bare 403 page. The
    app's own forms ask for JSON and show its `message`; a form the browser posted itself gets a page. Why it was
    refused goes to Django's log, never out."""
    if "application/json" in request.headers.get("Accept", ""):
        return JsonResponse({"error": "csrf_refused", "message": CSRF_REFUSED}, status=403)
    from urllib.parse import urlsplit
    from django.shortcuts import render

    # Back to the page the form was on, when the browser named one of this site's; never another site.
    referer = urlsplit(request.headers.get("Referer", ""))
    here = referer.scheme in {"http", "https"} and referer.netloc == request.get_host()
    path = referer.path
    # A browser reads a backslash as a slash, so a path with one could name another site.
    back = path if here and path.startswith("/") and not path.startswith("//") and "\\" not in path else "/"
    return render(
        request, "refused.html", {"section": "login", "message": CSRF_REFUSED, "back": back}, status=403
    )


NOT_DONE = (
    "Η ενέργεια δεν ολοκληρώθηκε."  # the page's own words for a refusal it cannot explain (static/app.js)
)

# Clear Greek sentences for user-reachable refusal codes that raise DomainError("code") without an inline message
# (Section 7 item 5: people see specific guidance while programs still read the unchanged `error` code).
USER_MESSAGES = {
    "active_html_not_exportable": (
        "Το διαδραστικό αρχείο HTML ανοίγει μόνο μέσα στην εφαρμογή και δεν κατεβαίνει ως αρχείο."
    ),
    "alert_action_not_allowed": "Αυτή η ενέργεια δεν επιτρέπεται για τη συγκεκριμένη ειδοποίηση.",
    "approved_script_required": "Γράψτε πρώτα το κείμενο για τον ήχο ή το βίντεο.",
    "approver_file_right_required": "Ο εγκρίνων δεν έχει πρόσβαση στο συνημμένο αρχείο.",
    "assigned_owner_not_authorized": "Ο συνεργάτης που επιλέξατε δεν έχει πρόσβαση σε αυτή την εργασία.",
    "automatic_topic_disabled": "Η αυτόματη απάντηση είναι ανενεργή για αυτό το θέμα.",
    "bank_pack_too_large": "Τα επιλεγμένα αρχεία ξεπερνούν το όριο μεγέθους. Επιλέξτε λιγότερα.",
    "bank_requests_come_from_clients": "Τα αιτήματα τράπεζας υποβάλλονται μόνο από τον πελάτη.",
    "business_identifier_mismatch": "Ο ΑΦΜ που δηλώσατε δεν αντιστοιχεί στον επιλεγμένο πελάτη.",
    "cannot_change_deliverable_right": "Δεν μπορεί να αλλάξει η κατηγορία πρόσβασης μιας υπάρχουσας αναφοράς.",
    "cannot_deactivate_self": "Δεν μπορείτε να απενεργοποιήσετε τον δικό σας λογαριασμό.",
    "cannot_grant_unheld_rights": "Δεν μπορείτε να δώσετε δικαιώματα που δεν έχετε.",
    "cannot_reinstate_self": "Δεν μπορείτε να επαναφέρετε τον δικό σας λογαριασμό.",
    "check_still_pending": "Ο έλεγχος AI για αυτή την αναφορά δεν έχει ολοκληρωθεί ακόμη.",
    "decision_conflict": "Η απόφαση άλλαξε ή έχει ήδη επιβεβαιωθεί. Ανανεώστε τη σελίδα.",
    "delivery_already_resolved": "Η κατάσταση αυτής της αποστολής δεν επιτρέπει πλέον αυτή την ενέργεια.",
    "device_revoked": (
        "Αυτή η συσκευή κλειδώθηκε. Συνδεθείτε από άλλη συσκευή σας ή ζητήστε νέο σύνδεσμο από το γραφείο."
    ),
    "document_changed": "Το αρχείο άλλαξε στο μεταξύ. Ανανεώστε τη σελίδα και δοκιμάστε ξανά.",
    "document_not_authorized": "Δεν επιτρέπεται η επισύναψη αυτού του αρχείου.",
    "draft_source_changed": "Οι πηγές του προσχεδίου άλλαξαν. Ανανεώστε τη σελίδα πριν το στείλετε.",
    "file_required": "Επιλέξτε πρώτα ένα αρχείο.",
    "invalid_approval_kind": "Ο τύπος έγκρισης δεν είναι έγκυρος.",
    "invalid_approver": "Επιλέξτε έγκυρο πρόσωπο με δικαίωμα εγκρίσεων.",
    "invalid_category": "Η κατηγορία αναφοράς δεν είναι έγκυρη.",
    "invalid_channels": "Επιλέξτε έγκυρα κανάλια ειδοποιήσεων.",
    "invalid_office_role": "Ο ρόλος γραφείου δεν είναι έγκυρος.",
    "invalid_push_subscription": "Τα στοιχεία ειδοποιήσεων της συσκευής δεν είναι έγκυρα.",
    "invalid_rights": "Τα δικαιώματα που επιλέξατε δεν είναι έγκυρα.",
    "invalid_task_state": "Η κατάσταση εργασίας δεν είναι έγκυρη.",
    "invalid_update_kind": "Ο τύπος ενημέρωσης δεν είναι έγκυρος.",
    "new_deliverable_version_required_for_changed_script": "Το κείμενο άλλαξε: χρειάζεται νέα έκδοση της αναφοράς.",
    "not_approver": (
        "Δεν έχετε δικαίωμα να απαντήσετε σε αυτό το αίτημα έγκρισης. Επικοινωνήστε με το γραφείο."
    ),
    "office_admin_required": "Αυτή η ενέργεια επιτρέπεται μόνο σε διαχειριστή γραφείου.",
    "person_is_client_member": (
        "Το πρόσωπο αυτό είναι ήδη μέλος του συγκεκριμένου πελάτη "
        "και δεν μπορεί να οριστεί συνεργάτης γραφείου σε αυτόν."
    ),
    "protected_membership": "Δεν μπορείτε να αλλάξετε τα δικαιώματα αυτού του μέλους.",
    "publication_check_stale": "Ο έλεγχος δημοσίευσης δεν ισχύει πλέον. Ανανεώστε τη σελίδα.",
    "publication_envelope_changed": "Τα στοιχεία της αναφοράς άλλαξαν. Στείλτε ξανά το αρχείο.",
    "publication_not_ready": "Η αναφορά δεν είναι έτοιμη για δημοσίευση. Ανανεώστε τη σελίδα.",
    "publish_office_document_first": "Δημοσιεύστε πρώτα το έγγραφο για να ζητήσετε έγκριση.",
    "push_binding_conflict": "Δεν ήταν δυνατή η σύνδεση των ειδοποιήσεων αυτής της συσκευής.",
    "rendered_review_required": "Επιβεβαιώστε ότι ελέγξατε το αρχείο όπως εμφανίζεται και προσθέστε σημείωση ελέγχου.",
    "request_too_large": "Το αίτημα ξεπερνά το επιτρεπόμενο μέγεθος.",
    "requester_unavailable": "Το πρόσωπο που έκανε την ερώτηση δεν είναι πλέον ενεργό.",
    "select_1_to_50_unique_files": "Επιλέξτε από 1 έως 50 διαφορετικά αρχεία.",
    "staff_already_active": "Ο συνεργάτης είναι ήδη ενεργός.",
    "update_already_processed": "Η ενημέρωση δεν βρίσκεται πλέον σε αναμονή ελέγχου.",
    "voice_reply_not_pending": "Δεν υπάρχει φωνητική απάντηση σε αναμονή αποστολής.",
}


def failure(exc):
    if isinstance(exc, (Http404, ObjectDoesNotExist)):
        return JsonResponse({"error": "not_found", "message": "Δεν βρέθηκε."}, status=404)
    # A refusal without words of its own is never shown as its code: the page prints `message` as it is, and a client
    # read «approval_conflict». Programs read `error`, which is unchanged.
    message = USER_MESSAGES.get(exc.code, NOT_DONE) if exc.message == exc.code else exc.message
    response = JsonResponse({"error": exc.code, "message": message}, status=exc.status)
    if getattr(
        exc, "retry_after", None
    ):  # busy with large files (core/capacity.py): worth asking again shortly
        response["Retry-After"] = str(exc.retry_after)
    return response


# Raised there, an error is the code's or the build's, never the request's: a missing static file's manifest entry
# answered every page 400.
RENDERING = ("django.template", "django.contrib.staticfiles", "whitenoise")


def log_invalid(exc):
    """Where a ValueError, TypeError or KeyError came from, for the logs: its type and the stack, never its message,
    which may quote what was sent (no client payload in logs)."""
    import logging
    import traceback

    logging.getLogger("techmerion.requests").warning(
        "Request refused as invalid (%s):\n%s",
        type(exc).__name__,
        "".join(traceback.format_tb(exc.__traceback__)).rstrip(),
    )


def invalid_request(exc):
    """A ValueError, TypeError, KeyError or ValidationError out of a view: mostly input no check named, answered 400.
    It may be a mistake in the code as well, which the 400 hid with nothing logged, so each is logged; and
    one raised while a template was rendered, or by the static files, is raised again: Django answers it 500 and logs
    it whole."""
    frame = exc.__traceback__
    while frame:
        if frame.tb_frame.f_globals.get("__name__", "").startswith(RENDERING):
            raise exc
        frame = frame.tb_next
    log_invalid(exc)
    # With the page's own words, as failure() gives a refusal that has none: the page printed «invalid_request».
    return JsonResponse({"error": "invalid_request", "message": NOT_DONE}, status=400)


def stage_files(request, business_id, most):
    """Encrypt and store every uploaded file before the business lock is taken (slow storage must never hold the
    lock). Only called after an access check; the locked transaction checks access again before using them. Only the
    `file` field is read, and never more files than the view takes: anything else is refused before a byte is
    stored."""
    from apps.documents.storage import stage_upload

    if not most or set(request.FILES) != {"file"}:  # a view that takes none: every endpoint stored one (id-7)
        raise DomainError("unexpected_file_field", status=400)
    if len(request.FILES.getlist("file")) > most:
        raise DomainError(
            "too_many_files",
            f"Έως {most} αρχεία ή σελίδες κάθε φορά." if most > 1 else "Ένα αρχείο κάθε φορά.",
        )
    for upload in request.FILES.getlist("file"):
        upload.staged = stage_upload(upload, business_id)


def check_access(request, right, office, owner):
    # The device, proved live by authenticated_device, opens what its person may open.
    request.membership = membership_for(request.user, right, office, owner)
    if request.membership.role in {"owner", "representative"}:
        # Whether conversations are kept apart, as this request starts: a switch made while it runs withholds what it
        # read under the wider rule (policy.still_holds).
        from apps.messaging.services import separate

        separate(request.membership)


def check_release(request, right, office, owner):
    """Read again before what a read built leaves: a device revoked through another business, or a member of staff
    deactivated by the firm, takes another lock than this business's chain, and a right removed meanwhile narrows what
    the answer may hold. Not after a change, which its own lock already orders, and which
    may be the revocation itself (locking one's own device)."""
    before = request.membership
    request.device = authenticated_device(request)
    check_access(request, right, office, owner)
    still_holds(before, request.membership)


@contextmanager
def business_phase(request, business_id, right, office, owner, lock, write=False):
    """One short transaction of a phased endpoint. With `lock`, it is the release gate: the audit-chain lock first,
    then the device and access are read again, so a revocation that committed meanwhile always wins. `write`: a change
    that read-only mode refuses, checked in every phase (a freeze may commit between two)."""
    with tenant_context(business_id, request.user.pk):
        if lock:
            check_access(
                request, right, office, owner
            )  # a nonmember must not wait on another business's lock
            from apps.audit.services import lock_audit_chain

            lock_audit_chain()
            request.device = authenticated_device(request)
        check_access(request, right, office, owner)
        if write:
            check_write()
        yield
        if lock and not write:  # a read, a ZIP's POST among them: checked again before it leaves
            check_release(request, right, office, owner)
        if lock and request.method not in {"GET", "HEAD"}:
            from .digest import refresh_after_change

            refresh_after_change()  # the office's numbers for this client (core/digest.py)


def endpoint(
    name,
    methods=("GET",),
    right=None,
    office=False,
    owner=False,
    write=True,
    phased=False,
    files=0,
    counts=True,
):
    """`write=False`: a POST that stays open while the business is read-only. `files`: how many uploaded files the
    view takes at most. `counts=False`: a change the office's numbers never count (a read receipt), so they are not
    counted again after it.

    `phased=True` is for endpoints that do slow storage I/O (file views, downloads, bank packs). The view runs with
    NO open transaction and opens short ones itself: `with request.tenant():` to authorize and read rows, then the
    I/O outside any transaction (PostgreSQL's idle-in-transaction timeout and the business lock never span it),
    then `with request.tenant(lock=True):` as the release gate that re-reads everything before audit and response."""

    def decorate(fn):
        if name in ENDPOINTS:
            raise RuntimeError("Duplicate endpoint")
        ENDPOINTS[name] = {
            "name": name,
            "methods": list(methods),
            "right": right,
            "office": office,
            "owner": owner,
            "scope": "business",
        }

        @wraps(fn)
        def wrapped(request, business_id, *args, **kwargs):
            if request.method not in methods:
                return JsonResponse({"error": "method_not_allowed"}, status=405)
            try:
                request.device = authenticated_device(request)
                if phased:
                    # A phased change (one that sends an email outside any transaction) is refused in read-only mode
                    # before its view is entered, as every other change is.
                    changes = write and request.method not in {"GET", "HEAD"}
                    request.tenant = lambda lock=False: business_phase(
                        request, business_id, right, office, owner, lock, changes
                    )
                    with request.tenant():  # the guard runs before the view is entered, as for every endpoint
                        pass
                    from .audit_context import request_context

                    with request_context(request, device=request.device):
                        return fn(request, business_id, *args, **kwargs)
                if request.FILES:
                    with tenant_context(business_id, request.user.pk):
                        check_access(request, right, office, owner)
                    stage_files(request, business_id, files)
                with tenant_context(business_id, request.user.pk):
                    # Two separate questions: does this request change state (then it takes the lock and re-reads
                    # access), and is it blocked while the business is read-only (the `write` flag)?
                    mutating = request.method not in {"GET", "HEAD"}
                    if mutating:
                        check_access(request, right, office, owner)
                        # Lock order rule for every business write: the audit chain first, then anything else.
                        # Writes for one business run one at a time, which rules out deadlocks between them.
                        # The early access check refuses nonmembers without contending on this lock. Re-read access
                        # and the device AFTER it too: a revocation committed while waiting must still win.
                        from apps.audit.services import lock_audit_chain

                        lock_audit_chain()
                        request.device = authenticated_device(request)
                    check_access(request, right, office, owner)
                    if mutating and write:
                        check_write()
                    from .audit_context import request_context

                    with request_context(request, device=request.device):
                        response = fn(request, business_id, *args, **kwargs)
                    if not mutating:
                        check_release(request, right, office, owner)
                    if mutating and counts and response.status_code < 400:
                        from .digest import refresh_after_change

                        refresh_after_change()  # the office's numbers for this client (core/digest.py)
                    return response
            except (DomainError, Http404, ObjectDoesNotExist) as e:
                if getattr(e, "code", "") == "server_busy" and "text/html" in request.headers.get(
                    "Accept", ""
                ):
                    from .capacity import busy_page

                    return busy_page(
                        request, e, business_id
                    )  # a download link or the ZIP button: said on a page
                if isinstance(e, DomainError) and wants_page(request):
                    if e.code in SIGN_IN_ERRORS:
                        return sign_in_redirect(request)
                    if e.code == "terms_acceptance_required":
                        return terms_redirect(request)
                    if e.code == "item_gone":  # its 30 days passed: said on a page, not as a JSON object
                        from django.shortcuts import render

                        return render(
                            request,
                            "gone.html",
                            {"section": "login", "message": e.message, "business_id": business_id},
                            status=410,
                        )
                return failure(e)
            except (ValueError, TypeError, KeyError, ValidationError) as e:
                return invalid_request(e)

        return wrapped

    return decorate


def service_credential(request, scope, private=False):
    """Bearer service credential with `scope`; for private routes also the private listener + worker network."""
    from django.conf import settings
    from .security_log import security_event  # one line for each refusal; the answers stay as they were

    if private and not from_private_network(request):
        security_event(request, "service_key_refused", "private_worker_network_required")
        raise DomainError("private_worker_network_required", status=403)
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        security_event(request, "service_key_refused", "no_key")
        raise DomainError("service_auth_required", status=401)
    credential = ServiceCredential.objects.filter(
        token_hash=token_digest(settings.TOKEN_PEPPER, auth[7:], "service"),
        revoked_at__isnull=True,
        expires_at__gt=timezone.now(),
    ).first()
    if not credential or scope not in credential.scopes:
        security_event(
            request,
            "service_key_refused",
            "scope_not_allowed" if credential else "unknown_or_ended",
            key=credential.id if credential else None,
        )
        raise DomainError("service_auth_required", status=401)
    return credential


def credential_live(credential):
    if not ServiceCredential.objects.filter(
        id=credential.id, revoked_at__isnull=True, expires_at__gt=timezone.now()
    ).exists():
        raise DomainError("service_auth_required", status=401)


@contextmanager
def service_phase(business_id, credential, lock, changes=False):
    with tenant_context(business_id):
        flags = check_write()
        credential_live(credential)
        if lock:
            from apps.audit.services import lock_audit_chain

            lock_audit_chain()
            flags = (
                check_write()
            )  # again under the lock: a freeze may have committed while this request waited
            credential_live(credential)
        yield flags
        # And again on leaving: a key revoked while the phase read takes nothing away. A key's revocation is
        # not serialised by any one client's lock, so only a check after the read can see it.
        credential_live(credential)
        if lock and changes:
            from .digest import refresh_after_change

            refresh_after_change()  # the office's numbers for this client (core/digest.py)


def service_endpoint(name, scope, methods=("POST",), private=False, phased=False, files=0, counts=True):
    def decorate(fn):
        ENDPOINTS[name] = {"name": name, "methods": list(methods), "scope": "service", "permission": scope}

        @wraps(fn)
        def wrapped(request, business_id, *args, **kwargs):
            if request.method not in methods:
                return JsonResponse({"error": "method_not_allowed"}, status=405)
            try:
                credential = service_credential(request, scope, private)
                if str(business_id) not in credential.business_ids:
                    from .security_log import security_event

                    security_event(request, "service_key_refused", "business_not_allowed", key=credential.id)
                    raise Http404
                request.credential = credential
                if phased:  # as for business endpoints: short transactions opened by the view itself
                    changes = counts and request.method not in {"GET", "HEAD"}
                    request.tenant = lambda lock=False: service_phase(business_id, credential, lock, changes)
                    from .audit_context import request_context

                    with request_context(request, credential=credential):
                        return fn(request, business_id, *args, **kwargs)
                if request.FILES:
                    with tenant_context(business_id):
                        check_write()
                    stage_files(request, business_id, files)
                with tenant_context(business_id):
                    check_write()
                    if request.method not in {"GET", "HEAD"}:
                        from apps.audit.services import lock_audit_chain

                        lock_audit_chain()  # same lock order rule as business writes
                        check_write()  # again under the lock, as for business writes
                        credential_live(
                            credential
                        )  # under the lock: a revocation may have committed meanwhile
                    from .audit_context import request_context

                    with request_context(request, credential=credential):
                        response = fn(request, business_id, *args, **kwargs)
                    credential_live(credential)  # a key revoked while it was answered gets no answer
                    if request.method not in {"GET", "HEAD"} and counts and response.status_code < 400:
                        from .digest import refresh_after_change

                        refresh_after_change()  # the office's numbers for this client (core/digest.py)
                    return response
            except (DomainError, Http404, ObjectDoesNotExist) as e:
                if getattr(e, "code", "") == "service_auth_required" and hasattr(request, "credential"):
                    from .security_log import (
                        security_event,
                    )  # accepted at the door, revoked or ended while it ran

                    security_event(
                        request, "service_key_refused", "ended_during_call", key=request.credential.id
                    )
                return failure(e)
            except (ValueError, TypeError, KeyError, ValidationError) as e:
                return invalid_request(e)

        from django.views.decorators.csrf import csrf_exempt

        # Bearer-only endpoint, never session-cookie authenticated. The mark lets a test hold every CSRF exemption to
        # these routes.
        wrapped.service_endpoint = name
        return csrf_exempt(wrapped)

    return decorate
