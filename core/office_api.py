"""The office's API, for its own automations and its agent (apps/businesses/assistant.py). The clients by ΑΦΜ and what
waits at each; their messages and files; and numbers, deadlines and payments, messages and files to many clients in one
call. Every request carries a key (Authorization: Bearer tmk_…) and acts as the firm's assistant, inside each client's
own space, by the rules of that client's pages: what the assistant could not do there, the key cannot do either.
docs/integrations/OFFICE_API.md describes it, and tools/office_mcp.py offers it to an agent."""

import uuid
from contextlib import contextmanager, nullcontext
from functools import wraps
from urllib.parse import quote
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.db.models import Exists, OuterRef
from django.http import Http404, HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from .errors import DomainError
from .http import (
    ENDPOINTS,
    NOT_DONE,
    USER_MESSAGES,
    failure,
    input_data,
    invalid_request,
    log_invalid,
    stage_files,
)
from .policy import OFFICE, check_write, membership_for, still_holds
from .tenancy import identity_context, tenant_context
from .validation import json_object

# Clients in one call, each in its own transaction with every check of its page, as the office's own form sends them
# (core/office.py COMPOSE_GROUP): more would hold one of the server's two web workers too long.
MOST_ITEMS = 25
PAGE = 50
NOT_FOUND = "Δεν βρέθηκε πελάτης με αυτό το ΑΦΜ."
# The answers that refuse the key itself (apps/businesses/assistant.py): each leaves one line in the security log.
KEY_REFUSALS = {"office_key_refused", "office_key_network", "office_key_scope"}


def key_endpoint(name, scopes, methods=("GET",)):
    """`scopes`: what the key must allow, one for every method or {method: scope}; None for any live key."""

    def decorate(fn):
        if name in ENDPOINTS:
            raise RuntimeError("Duplicate endpoint")
        ENDPOINTS[name] = {
            "name": name,
            "methods": list(methods),
            "scope": "office_key",
            "permission": scopes,
        }

        @wraps(fn)
        def wrapped(request, *args, **kwargs):
            from apps.businesses.assistant import authenticate
            from .audit_context import request_context

            if request.method not in methods:
                return JsonResponse({"error": "method_not_allowed"}, status=405)
            try:
                request.key = authenticate(
                    request, scopes.get(request.method) if isinstance(scopes, dict) else scopes
                )
                with request_context(request, office_key=request.key):
                    response = fn(request, *args, **kwargs)
                if request.method in {
                    "GET",
                    "HEAD",
                }:  # the key revoked while a read was put together
                    from apps.businesses.assistant import still_live

                    still_live(request.key)
                return response
            except (DomainError, Http404, ObjectDoesNotExist) as e:
                if getattr(e, "code", "") in KEY_REFUSALS:
                    from .security_log import ids_of, security_event

                    security_event(request, "office_key_refused", e.code, **ids_of(request))
                return failure(e)
            except (ValueError, TypeError, KeyError, ValidationError) as e:
                return invalid_request(e)

        # Bearer only, never a session cookie: the mark lets a test hold every CSRF exemption to these routes.
        wrapped.service_endpoint = name
        return csrf_exempt(wrapped)

    return decorate


def handled(key):
    """[(client, the assistant's membership there)] in name order: its active office memberships, in active clients of
    its own firm, the office's own space aside. Read in one go outside any client's space."""
    from apps.businesses.models import Business, Membership
    from apps.businesses.services import name_order
    from .office import own_space

    own = str(own_space(key.firm_id))
    with identity_context(key.person_id):
        members = {
            m.business_id: m
            for m in Membership.unscoped.filter(person_id=key.person_id, active=True, role__in=OFFICE)
        }
        clients = [
            b
            for b in Business.objects.filter(id__in=list(members), active=True, firm_id=key.firm_id)
            if str(b.id) != own
        ]
    return sorted(((b, members[b.id]) for b in clients), key=lambda pair: name_order(pair[0].name))


def _client(key, afm):
    """The one client with this ΑΦΜ that handled() would list, read alone: a call for each of 500 clients loaded and
    sorted all 500 every time."""
    from apps.businesses.models import Business, Membership
    from .office import own_space

    if not isinstance(afm, str) or len(afm) != 9 or not afm.isdigit():
        raise DomainError("invalid_afm", "Το ΑΦΜ έχει 9 ψηφία.", 400)
    with identity_context(key.person_id):
        mine = Membership.unscoped.filter(
            person_id=key.person_id, active=True, role__in=OFFICE, business_id=OuterRef("id")
        )
        found = (
            Business.objects.filter(afm=afm, active=True, firm_id=key.firm_id)
            .filter(Exists(mine))
            .exclude(id=own_space(key.firm_id))
            .order_by("name")
            .first()
        )
    if not found:
        raise DomainError("client_not_found", NOT_FOUND, 404)
    return found


def _named(key, afms):
    """{ΑΦΜ: client} for the ΑΦΜs a batch names, of the clients handled() would list. A batch for a few clients read
    and sorted every client the assistant handles, with its membership at each."""
    from apps.businesses.models import Business, Membership
    from .office import own_space

    wanted = {afm for afm in afms if isinstance(afm, str) and len(afm) == 9 and afm.isdigit()}
    if not wanted:
        return {}
    with identity_context(key.person_id):
        mine = Membership.unscoped.filter(
            person_id=key.person_id, active=True, role__in=OFFICE, business_id=OuterRef("id")
        )
        found = (
            Business.objects.filter(afm__in=wanted, active=True, firm_id=key.firm_id)
            .filter(Exists(mine))
            .exclude(id=own_space(key.firm_id))
        )
        return {b.afm: b for b in found}


@contextmanager
def inside(key, business, right=None, lock=False, write=False):
    """One transaction in a client's space as the assistant, by its pages' rules (membership_for). With `lock`, the
    client's audit chain and the key read again under it; a write first takes its individual key gate, then the
    client's chain. `write`: refused while the client is
    read-only, and the office's numbers for the client counted again after it (core/digest.py). For a read, the key
    and the assistant's membership are read again once the block is done, before anything it built leaves: the key's
    revocation takes the firm's lock, not this client's, and could commit while the answer was put together. So a read
    builds its whole answer inside the block, and the check comes after it."""
    from apps.audit.services import lock_audit_chain
    from apps.businesses.assistant import still_live, write_gate

    # The key gate outlives the tenant transaction's commit. Revocation cannot finish before this write settles.
    with write_gate(key) if write else nullcontext(), tenant_context(business.id, key.person_id):
        if lock:
            lock_audit_chain()
            still_live(key)
        member = membership_for(key.person, right, office=True)
        if write:
            check_write()
        yield member
        if not write:  # what was read, with the rights it was built with; a change is ordered by its own lock
            still_live(key)
            still_holds(member, membership_for(key.person, right, office=True))
        if lock and write:
            from .digest import refresh_after_change

            refresh_after_change()


def _cursor(request):
    value = request.GET.get("before") or None
    if value is None:
        return None
    try:
        return uuid.UUID(value)
    except ValueError:
        raise DomainError("invalid_cursor", status=400)


def _each(request, right, handle, refuse=None):
    """{"items": [{"afm": …, …}, …]}: each item to its own client, in its own transaction, in order. One that cannot be
    done now is answered with why and changes nothing there; the others go ahead. 200 when all were done, else 207.
    `refuse(items)`: {place: DomainError} for items that cannot stand together in one call, found before anything is
    written: none of them is done."""
    items = input_data(request).get("items")
    if not isinstance(items, list) or not items or not all(isinstance(item, dict) for item in items):
        raise DomainError("items_required", 'Στείλτε {"items": [...]} με ένα τουλάχιστον στοιχείο.')
    if len(items) > MOST_ITEMS:
        raise DomainError("too_many_items", f"Έως {MOST_ITEMS} πελάτες σε κάθε κλήση.", 413)
    clients = _named(request.key, [item.get("afm") for item in items])
    refused = refuse(items) if refuse else {}
    results = []
    for place, item in enumerate(items):
        afm = item.get("afm") if isinstance(item.get("afm"), str) else None
        try:
            if afm not in clients:
                raise DomainError("client_not_found", NOT_FOUND, 404)
            if place in refused:
                raise refused[place]
            with inside(request.key, clients[afm], right, lock=True, write=True) as member:
                results.append({"afm": afm, "ok": True, **handle(item, member)})
        except DomainError as e:
            results.append(
                {
                    "afm": afm,
                    "ok": False,
                    "error": e.code,
                    "message": USER_MESSAGES.get(e.code, NOT_DONE) if e.message == e.code else e.message,
                }
            )
        except (Http404, ObjectDoesNotExist):
            results.append({"afm": afm, "ok": False, "error": "not_found", "message": NOT_FOUND})
        except (ValueError, TypeError, KeyError, ValidationError) as e:
            log_invalid(e)  # it may be a mistake in the code too (core/http.py invalid_request)
            results.append(
                {"afm": afm, "ok": False, "error": "invalid_item", "message": "Λάθος μορφή στοιχείου."}
            )
    done = sum(1 for result in results if result["ok"])
    return JsonResponse({"done": done, "results": results}, status=200 if done == len(results) else 207)


@key_endpoint("office_api_key", None)
def whoami(request):
    """The key itself: its name, what it allows and until when, and the office it serves."""
    from apps.businesses.models import Firm

    key = request.key
    return JsonResponse(
        {
            "name": key.name,
            "scopes": key.scopes,
            "networks": key.networks,
            "expires_at": key.expires_at.isoformat(),
            "office": Firm.objects.get(id=key.firm_id).name,
        }
    )


@key_endpoint("office_api_clients", "clients:read")
def clients(request):
    """Every client the assistant handles, with what waits there: the office's start page as numbers (core/digest.py),
    in a few queries for up to 500 clients."""
    from apps.businesses.assistant import still_live
    from .office import ACCESS_CHANGED, authority, client_rows

    given = handled(request.key)
    rows = client_rows(request.key.person, given, "")
    # Built first, then the key and the authority read again: a change while it was built withholds it.
    response = JsonResponse(
        {
            "clients": [
                {
                    "afm": row["business"].afm,
                    "name": row["business"].name,
                    "attention": row["attention"],
                    "alerts": row["alert_count"],
                    "tasks": row["task_count"],
                    "publications": row["publishing"],
                    "deadlines": row["deadlines"],
                    "requests": row["requests"],  # documents asked for: open, late, answered
                    "people": {
                        "activated": row["activated"],
                        "pending": row["pending"],
                        "lapsed": row["lapsed"],
                    },
                    "security_changes": row["security"],
                    "unopened": {
                        "count": row["unopened"],
                        "days_left": row["unopened_days"],
                        "until": row["unopened_until"].isoformat() if row["unopened_until"] else None,
                    },
                }
                for row in rows
            ]
        }
    )
    still_live(request.key)  # a revocation that committed while a client's numbers were counted wins
    if authority(handled(request.key)) != authority(given):  # a client removed or narrowed meanwhile
        raise DomainError("access_changed", ACCESS_CHANGED, 403)
    return response


@key_endpoint("office_api_client", "clients:read")
def client(request, afm):
    """What waits at one client, as its office page shows it: open alerts and tasks, open deadlines and payments,
    reports waiting for a person, and whether the client's people activated the app. Titles only: what clients wrote
    is read through their messages, with content:read."""
    from apps.businesses.services import alert_subject_name
    from apps.obligations.models import Obligation
    from apps.obligations.services import payment, visible
    from .office import client_summary

    business = _client(request.key, afm)
    with inside(request.key, business) as member:
        summary = client_summary(request.key.person, member, business, tasks_shown=PAGE, previews=False)
        deadlines = []
        for item in visible(
            member.rights,
            Obligation.objects.filter(status__in=["open", "received", "proof"]).order_by("due_at"),
        )[:100]:
            paid = payment(item)
            deadlines.append(
                {
                    "id": str(item.id),
                    "title": item.title,
                    "due_at": item.due_at.isoformat(),
                    "status": item.status,
                    "category": item.category or None,
                    "amount": paid["amount"] if paid else None,
                    "key": item.external_key or None,
                }
            )
        alerts = [
            {"kind": alert.kind, "since": alert.created_at.isoformat(), "about": alert_subject_name(alert)}
            for alert in summary["alerts"]
        ]
        from apps.obligations.document_requests import for_api

        requests, requests_next = for_api(member.rights)  # the documents asked for, not closed yet
        from apps.notifications.security import recent

        security = recent()  # how many, never what: the changes themselves are in the client's audit trail
        unopened = summary["unopened"]  # the office's files nobody there opened yet, soonest to leave first
        tasks = [
            {
                "id": str(row["task"].id),
                "title": row["task"].title,
                "status": row["task"].status,
                "since": row["task"].created_at.isoformat(),
            }
            for row in summary["tasks"]
        ]
        from apps.numbers.services import quarterly

        return JsonResponse(
            {
                "afm": business.afm,
                "name": business.name,
                "attention": summary["attention"],
                "figures_period": "quarter" if quarterly() else "month",
                "alerts": alerts,
                "alert_count": summary["alert_count"],
                "tasks": tasks,
                "task_count": summary["task_count"],
                "deadlines": deadlines,
                "deadline_counts": summary["deadlines"],
                "requests": requests,
                "requests_next": requests_next,
                "request_counts": summary["requests"],
                "publications": summary["publishing"],
                "people": {
                    "activated": summary["activated"],
                    "pending": len(summary["pending"]),
                    "lapsed": len(summary["lapsed"]),
                },
                "security_changes": security,
                "unopened": [
                    {
                        "id": str(item.id),
                        "title": item.title,
                        "shelf": item.shelf,
                        "period": item.period or None,
                        "published_at": item.published_at.isoformat(),
                        "available_until": item.until.isoformat(),
                        "days_left": item.days_left,
                    }
                    for item in unopened
                ],
                "unopened_count": summary["unopened_count"],
            }
        )


@key_endpoint("office_api_requests_read", "clients:read")
def client_requests(request, afm):
    """The documents asked for and not closed, 100 at a time, oldest request first, after the line ?after=<id> (the
    `requests_next` of client() or `next` here), as client() gives the first 100."""
    from apps.obligations.document_requests import for_api

    business = _client(request.key, afm)
    value = request.GET.get("after") or None
    try:
        after = uuid.UUID(value) if value else None
    except ValueError:
        raise DomainError("invalid_cursor", status=400)
    with inside(request.key, business) as member:
        lines, more = for_api(member.rights, after=after)
        return JsonResponse({"requests": lines, "next": more})


@key_endpoint("office_api_messages_read", "content:read")
def client_messages(request, afm):
    """The client's messages, newest first, PAGE at a time (?before=<id> for older ones), as the office inbox reads
    them, without marking any read: the office's people still see them as new. Each read is in the client's audit
    trail."""
    from apps.audit.services import record
    from apps.messaging.services import message_rows, present_messages

    business = _client(request.key, afm)
    before = _cursor(request)
    with inside(request.key, business, "messages", lock=True) as member:
        rows, more = message_rows(request.key.person, member, before, PAGE)
        shown = present_messages(request.key.person, member, rows, more)
        record("api.messages_read", member.id, request.key.person, {"count": len(shown)})
        # Who wrote it, whom it answered and which message it replies to: ids of the client's people.
        by_id = {str(row.id): row for row in rows}
        return JsonResponse(
            {
                "messages": [
                    {
                        "id": m["id"],
                        "at": m["created_at"],
                        "direction": m["direction"],
                        "author": m["author"],
                        "body": m["body"],
                        "sender_id": by_id[m["id"]].sender_id,
                        "recipient_id": by_id[m["id"]].audience_person_id,
                        "reply_to": str(by_id[m["id"]].reply_to_id) if by_id[m["id"]].reply_to_id else None,
                        "channel": m["channel"],
                        "automatic": m["automatic"],
                        "expired": m["expired"],
                        "read": m["read"],
                        "file": {
                            "id": m["document_id"],
                            "name": m["document_name"],
                            "mime": m["document_mime"],
                            "state": m["document_state"],
                        }
                        if m["document_id"]
                        else None,
                    }
                    for m in reversed(shown)
                ],
                "next": str(rows[-1].id) if more else None,
            }
        )


@key_endpoint("office_api_files", {"GET": "content:read", "POST": "files:write"}, methods=("GET", "POST"))
def client_files(request, afm):
    """GET: the client's files, newest first, 100 at a time (?before=<id>; ?on=folder, bank, voice or sent for one
    shelf), as the office sees them; `delivery`: the id of the delivery an office file came as, null for any
    other file. POST: a file for the client, see send_file."""
    from apps.audit.services import record
    from apps.documents.services import (
        SHELVES,
        available_until,
        display_name,
        scan_word,
        shelf,
        visible_documents,
    )

    business = _client(request.key, afm)
    if request.method == "POST":
        return send_file(request, business)
    on = request.GET.get("on") or None
    if on is not None and on not in SHELVES:
        raise DomainError("invalid_shelf", "Ράφι: folder, bank, voice ή sent.", 400)
    before = _cursor(request)
    with inside(request.key, business, lock=True) as member:
        documents, more = visible_documents(request.key.person, member, before, 100, on)
        record("api.files_listed", member.id, request.key.person, {"count": len(documents)})
        # The delivery each office file came as: what figures/ takes as `delivery`, to name the exact report a
        # period's figures were read from.
        from apps.publishing.models import Submission

        deliveries = {
            document: str(ident)
            for document, ident in Submission.objects.filter(
                document_id__in=[d.id for d in documents]
            ).values_list("document_id", "id")
        }
        return JsonResponse(
            {
                "files": [
                    {
                        "id": str(d.id),
                        "name": display_name(d),
                        "mime": d.mime,
                        "size": d.size,
                        "sha256": d.sha256,
                        "delivery": deliveries.get(d.id),
                        "shelf": shelf(d),
                        "at": d.created_at.isoformat(),
                        "state": scan_word(d),
                        "gone": bool(d.purged_at),
                        "available_until": until.isoformat() if (until := available_until(d)) else None,
                    }
                    for d in documents
                ],
                "next": str(documents[-1].id) if more else None,
            }
        )


def send_file(request, business):
    """multipart: `file`, and `metadata` as JSON {"title", "period" (2026-09), "sha256" of the file, "key"; optional
    "category" ("bank" for the client's bank folder, "payroll" for those with the payroll right), "kind",
    "source_ref"}: a file for the client, checked and published as the office's systems' files are (publishing.submit
    with automatic publication: a file the checks stop waits for a person). The client is told, and has it 30 days.
    `key` names it: sent again, the first one is answered, with its state now: `published`, or `superseded` once a
    later report of the same deliverable replaced it, or `withdrawn`; and `gone` once it is no way to its report
    any more (publishing.unreachable): a new key sends the file again.
    With "figures" in the metadata (a period's amounts as figures/ takes them, for a key that also has
    `numbers:write`): the figures the report was read from, kept with this delivery in the same step
    (numbers.came_with) and answered as `figures`: "pending" while the report is in its checks, or {"error",
    "message"} for figures that cannot be taken, the file kept all the same. Sent in a second call, they were lost
    when the connection dropped between the two, and the report was published without them.
    `needs_person`: this installation runs no AI check, so what passes the others waits for «Δημοσίευση»."""
    from apps.numbers.services import came_with
    from apps.publishing.services import standing, submit, unreachable, wanted_check

    fields = json_object(request.POST.get("metadata") or "{}")
    key = fields.get("key")
    if not isinstance(key, str) or not key.strip():
        raise DomainError("key_required", "Δώστε ένα κλειδί (key) για κάθε αρχείο.")
    figures, no_numbers = fields.get("figures"), None
    if figures is not None and "numbers:write" not in request.key.scopes:
        # As a figures/ call of this key would be refused, with its line in the security log: the file still goes.
        from .security_log import ids_of, security_event

        no_numbers = DomainError("office_key_scope", "Το κλειδί δεν επιτρέπει αυτή την ενέργεια.", 403)
        security_event(request, "office_key_refused", no_numbers.code, **ids_of(request))
    metadata = {
        "title": fields.get("title"),
        "period": fields.get("period"),
        "sha256": fields.get("sha256"),
        "afm": business.afm,
        "idempotency_key": key.strip(),
        "source_ref": fields.get("source_ref") or "api:" + key.strip()[:150],
    }
    metadata.update(
        {name: fields[name] for name in ("category", "kind") if isinstance(fields.get(name), str)}
    )
    if "file" not in request.FILES:
        raise DomainError("file_required", "Επισυνάψτε το αρχείο (file).")
    right = "payroll" if metadata.get("category") == "payroll" else "reports"
    with inside(request.key, business, right, write=True):
        pass  # access first: nothing is stored for a client the key cannot send to
    stage_files(request, business.id, 1)  # encrypted and stored before the lock, as every upload
    with inside(request.key, business, right, lock=True, write=True):
        item, new = submit(request.FILES["file"], metadata, request.key.person, "api", True)
        answer = {}
        if figures is not None:
            answer["figures"] = came_with(item, figures, request.key.person, refused=no_numbers)
        gone = unreachable(item)  # also once the report that replaced it was withdrawn: the client reads none
        status = standing(item)  # of the report once published: a correction may have replaced it since
    return JsonResponse(
        {
            "id": str(item.id),
            "status": status,
            "created": new,
            "gone": gone,
            "needs_person": not wanted_check(),
            **answer,
        },
        status=201 if new else 200,
    )


@key_endpoint("office_api_file", "content:read")
def client_file(request, afm, document_id):
    """One file's bytes, as «Λήψη» gives them: read with no transaction open, then released under the lock with every
    check again (core/views.py _released_file). A web page is never given as a file (its scripts would run outside
    the reader)."""
    from apps.audit.services import record
    from apps.documents.services import accessible_document, download_name
    from apps.documents.storage import read_object
    from .policy import check_download

    business = _client(request.key, afm)
    with inside(request.key, business):
        check_download()
        document = accessible_document(request.key.person, document_id)
        if document.mime == "text/html":
            raise DomainError("active_html_not_exportable", status=409)
    from . import capacity

    capacity.for_download(document.size)  # room for a large file, or 503 and Retry-After
    raw = read_object(document)
    with inside(request.key, business, lock=True):
        check_download()
        current = accessible_document(request.key.person, document_id)
        if current.sha256 != document.sha256:
            raise DomainError("document_changed", status=409)
        record("document.download", current.id, request.key.person)
        response = HttpResponse(raw, content_type="application/octet-stream")
        response["Content-Disposition"] = "attachment; filename*=UTF-8''" + quote(download_name(current))
        response["X-Content-Type-Options"] = "nosniff"
        response["X-Techmerion-Sha256"] = current.sha256
        return response


@key_endpoint("office_api_figures", "numbers:write", methods=("POST",))
def figures(request):
    """{"items": [{"afm", "months": [{"month": "2026-09", "income": "1234.56", "expenses": "789.00", "vat": "-12.00",
    "as_of": "2026-09-30"}]}]}: each client's months from the office's own systems, as api/figures/ takes them for one
    client (numbers.save_month, from myDATA): a month the office entered or marked final is kept, the same figures
    again are "unchanged". A client the office set to quarters takes quarters ("quarter": "2026-Q3") and refuses
    months, and the other way round; income left out is income not confirmed yet, which the client does not see. A
    period given twice for one client, in one item or in two, is refused before anything is written for that client: of
    55.000 and 20.000 sent for one quarter in two items both were answered saved and the second stayed. With `report`
    (the SHA-256 of the report file the figures were read from) and `delivery` (the id that file's sending was answered
    with, or the folder's listing gives) a period follows that exact report: "pending" while it is in its checks, saved
    when it is published; "superseded", "withdrawn" or "rejected" when it is no longer or never was the client's
    current report; another set of figures for the same report is refused (`report_figures_differ`; save_month)."""
    from apps.numbers.services import save_month

    def repeated(items):
        """{place: DomainError} for every item that shares a client and period with another item of the call."""
        places = {}
        for place, item in enumerate(items):
            months = item.get("months")
            if isinstance(item.get("afm"), str) and isinstance(months, list):
                for month in months:
                    if isinstance(month, dict):
                        key = str(month.get("quarter") or month.get("month") or "").strip()
                        if key:
                            places.setdefault((item["afm"], key), set()).add(place)
        refused = {}
        for (_afm, key), found in sorted(places.items()):
            if len(found) > 1:
                where = ", ".join(str(place + 1) for place in sorted(found))
                for place in found:
                    refused.setdefault(
                        place,
                        DomainError(
                            "duplicate_period",
                            f"Η περίοδος {key} υπάρχει για τον ίδιο πελάτη στα στοιχεία {where} της αποστολής: "
                            "δεν γράφτηκε κανένα από αυτά. Στείλτε κάθε περίοδο μία φορά.",
                            400,
                        ),
                    )
        return refused

    def handle(item, _member):
        months = item.get("months")
        if (
            not isinstance(months, list)
            or not 1 <= len(months) <= 36
            or not all(isinstance(m, dict) for m in months)
        ):
            raise DomainError("invalid_months", "Από 1 έως 36 μήνες για κάθε πελάτη.")
        seen_periods = set()
        for month in months:
            period_key = str(month.get("quarter") or month.get("month") or "").strip()
            if period_key:
                if period_key in seen_periods:
                    raise DomainError(
                        "duplicate_period",
                        f"Η περίοδος {period_key} υπάρχει πάνω από μία φορά στην ίδια αποστολή.",
                        400,
                    )
                seen_periods.add(period_key)
        saved = []
        for month in months:
            try:
                row, outcome = save_month(month, request.key.person, source="mydata")
            except DomainError as e:
                raise DomainError(
                    e.code, f"{month.get('quarter') or month.get('month')}: {e.message}", e.status
                )
            saved.append({"month": row.month, "status": outcome, "final": row.final})
        return {"months": saved}

    return _each(request, "reports", handle, repeated)


@key_endpoint("office_api_figures_period", "numbers:write", methods=("POST",))
def figures_period(request):
    """{"items": [{"afm", "figures_period": "month" | "quarter"}]}: many clients' numbers by month or by quarter, as
    the office sets one client on its page. The periods already there stay; the client sees those of the kind set, and
    figures/ takes only that kind. `changed` is false for a client already set so."""
    from apps.numbers.services import set_figures_period

    def handle(item, _member):
        value, changed = set_figures_period(item.get("figures_period"), request.key.person)
        return {"figures_period": value, "changed": changed}

    return _each(request, "reports", handle)


@key_endpoint("office_api_obligations", "obligations:write", methods=("POST",))
def obligations(request):
    """{"items": [{"afm", "key", "title", "action_text", "due_date" or "due_at", "reminders"?}]}, or for a payment
    {"afm", "key", "category", "amount", "code", "due_date"}: as the office's form takes them (create_obligation),
    with `key`, the automation's own name for each: sent again, the first one is answered. One already past is refused
    (due_in_past), that item alone."""
    from apps.obligations.services import create_obligation

    def handle(item, member):
        key = item.get("key")
        if not isinstance(key, str) or not key.strip():
            raise DomainError("key_required", "Δώστε ένα κλειδί (key) για κάθε προθεσμία.")
        if key.strip().startswith("form:"):
            raise DomainError("key_reserved", "Το κλειδί δεν μπορεί να αρχίζει με «form:».", 400)
        fields = {name: value for name, value in item.items() if name not in ("afm", "key")}
        made, new = create_obligation(
            fields, request.key.person, member.rights, key=key.strip(), future_only=True
        )
        return {"key": key.strip(), "id": str(made.id), "created": new}

    return _each(request, "tasks", handle)


@key_endpoint("office_api_messages", "messages:write", methods=("POST",))
def messages(request):
    """{"items": [{"afm", "key", "body"}]}: a message from the office to each client, as from «Αποστολή σε
    πελάτες»; the client's people are told. `key` names it: sent again, it is not sent twice."""
    from apps.messaging.models import Message
    from apps.messaging.services import post_message
    from .office import COMPOSED_NOTICE

    def handle(item, _member):
        key, body = item.get("key"), item.get("body")
        if not isinstance(key, str) or not key.strip():
            raise DomainError("key_required", "Δώστε ένα κλειδί (key) για κάθε μήνυμα.")
        if not isinstance(body, str) or not body.strip():
            raise DomainError("message_empty_or_too_long", "Γράψτε το μήνυμα.")
        new = not Message.objects.filter(sender=request.key.person, client_reference=key.strip()).exists()
        message = post_message(request.key.person, body, client_reference=key.strip(), notice=COMPOSED_NOTICE)
        return {"key": key.strip(), "id": str(message.id), "created": new}

    return _each(request, "messages", handle)


@key_endpoint("office_api_requests", "requests:write", methods=("POST",))
def document_requests(request):
    """{"items": [{"afm", "key", "lines": ["title", or {"title", "period"?, "note"?}], "due_date" or "due_at"?,
    "reminders"?}]}: documents asked of each client, as the client's page asks for them (document_requests.ask), with
    `key`, the automation's own name for each request: sent again, the first one is answered. The client's people with
    the tasks right are told once per request."""
    from apps.obligations.document_requests import ask

    def handle(item, _member):
        key = item.get("key")
        if not isinstance(key, str) or not key.strip():
            raise DomainError("key_required", "Δώστε ένα κλειδί (key) για κάθε αίτημα.")
        if key.strip().startswith("form:"):  # the office's own form's names (core/views.request_create)
            raise DomainError("key_reserved", "Τα κλειδιά που αρχίζουν με «form:» είναι δεσμευμένα.")
        if not isinstance(item.get("lines"), list):
            raise DomainError("lines_required", "Στείλτε τα έγγραφα ως λίστα (lines).")
        fields = {
            name: item.get(name) for name in ("lines", "due_date", "due_at", "reminders") if name in item
        }
        made, lines, new = ask(fields, request.key.person, key=key.strip())
        return {
            "key": key.strip(),
            "id": str(made.id),
            "created": new,
            "lines": [str(line.id) for line in lines],
        }

    return _each(request, "tasks", handle)


@key_endpoint("office_api_requests_close", "requests:write", methods=("POST",))
def close_requests(request):
    """{"items": [{"afm", "line", "revision", "action"}]}: the office has the client's answer to a document it asked
    for (`action` "close", the default, as «Κλείσιμο» on the client's page: the files sent are then held as
    received; refused with `request_checking` while one of them is still being checked for viruses, and with
    `nothing_received` on a line the client has not answered, or answered only with files none of which passed
    that check), or needs the document no longer (`action` "drop",
    as «Δεν χρειάζεται πια»: the line closes and nothing is received). Closed already, it stays closed as it was.
    The line's `revision` (from the lines) is required: a close sent again after a person opened the line again,
    after the client answered it again, or after the virus check of one of its files ended, is refused, not done."""
    from apps.obligations.document_requests import settle
    from apps.obligations.models import RequestLine

    def handle(item, _member):
        line = item.get("line")
        if not isinstance(line, str) or not RequestLine.objects.filter(id=uuid.UUID(line)).exists():
            raise DomainError("line_not_found", "Δεν βρέθηκε αυτό το έγγραφο στον πελάτη.", 404)
        action = item.get("action", "close")
        if action not in ("close", "drop"):
            raise DomainError(
                "invalid_action",
                "Ενέργεια: close (το γραφείο έχει την απάντηση) ή drop (δεν χρειάζεται πια).",
                400,
            )
        done = settle(request.key.person, line, action, item.get("revision"))
        return {"line": line, "status": done.status, "closed_as": done.closed_as or None}

    return _each(request, "tasks", handle)


ACTIVITY_PAGE = 200  # events of a client's audit trail in one call


@key_endpoint("office_api_activity", "activity:read")
def client_activity(request, afm):
    """What happened at one client in a period (?since=&until=: days, Greek time, or moments with their time zone; by
    default the last 90 days, at most a year), newest first, ACTIVITY_PAGE events of its audit trail at a time
    (?before=<next>): as «Εξαγωγή δραστηριότητας» gives it to the office's administrators (apps/audit/activity.py),
    each line by the assistant's rights at the client, never what anyone wrote. A page may hold fewer lines than
    events, or more (a ZIP of chosen files is a line for each); `next` is null at the end. Each read is in the
    client's audit trail."""
    return _activity(request, afm, security=False)


@key_endpoint("office_api_security", "activity:read")
def client_security(request, afm):
    """The client's security changes alone, as client_activity reads them: devices activated, locked or replaced,
    people invited, their rights changed or removed, the office's access given, changed or taken, a spent link used
    again, the client's security switches changed."""
    return _activity(request, afm, security=True)


def _activity(request, afm, security):
    from django.utils import timezone
    from apps.audit import activity
    from apps.audit.services import record

    business = _client(request.key, afm)
    since, until = activity.period(request.GET.get("since"), request.GET.get("until"))
    before = activity.cursor(request.GET.get("before"))
    with inside(
        request.key, business
    ):  # which events: the chain is only read, so the client's writes never wait
        events, more = activity.events(since, until, before, ACTIVITY_PAGE, security)
    with inside(
        request.key, business, lock=True
    ) as member:  # the release gate: the key and its rights read again
        lines = activity.lines(request.key.person, member, events)
        record(
            "api.security_read" if security else "api.activity_read",
            member.id,
            request.key.person,
            {"since": since.isoformat(), "until": until.isoformat(), "count": len(lines)},
        )

        def shown(moment):  # Greek time, with its offset
            return timezone.localtime(moment).isoformat()

        return JsonResponse(
            {
                "afm": business.afm,
                "since": shown(since),
                "until": shown(until),
                "events": [
                    {
                        "at": shown(line["at"]),
                        "who": line["who"],
                        "event": line["event"],
                        "action": line["action"],
                        "what": line["what"],
                        "device": line["device"] or None,
                    }
                    for line in lines
                ],
                "next": str(more) if more else None,
            }
        )
