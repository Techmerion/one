"""Workflow views: office_pages."""

from apps.ai_jobs.models import AIJob
from apps.ai_jobs.models import AutoAnswerTopic
from apps.ai_jobs.models import KnowledgeItem
from apps.approvals.models import Approval
from apps.approvals.services import visible_approvals
from apps.audit.services import record
from apps.businesses.models import Business
from apps.businesses.models import BusinessSettings
from apps.businesses.models import Membership
from apps.decisions.models import Decision
from apps.notifications.models import Notification
from apps.publishing.models import Version
from apps.updates.models import UpdateItem
from core.errors import DomainError
from core.http import endpoint
from core.policy import OFFICE
from core.policy import RIGHTS
from core.policy import membership_for
from core.runtime import decrypt_text
from core.runtime import encrypt_text
from core.validation import deep_link
from core.validation import text
from django.conf import settings
from django.http import Http404
from django.http import JsonResponse
from django.shortcuts import render
from django.utils import timezone
from ._shared import MAX_FILES_PER_SEND, context, input_data, respond
from .publishing import period_choices


def _office_page(request, business_id, part):
    """The office's pages for one client, each a page of the client's menu 2026
    ("even for us, it should be cleaner. We don't mind having more things on the sidebar rather than clustering too
    much everything together"): the overview keeps what waits for the office, the files the client has not opened and
    the latest reports; the numbers, the deadlines and payments, the documents asked for, the approvals and decisions,
    the updates and the access each have their own. The client's own pages are a click away, under «Τι βλέπει ο
    πελάτης»."""
    from apps.publishing.services import readable_versions
    from core.office import client_summary

    business = Business.objects.get(id=business_id)
    rights = request.membership.rights
    extra = {"part": part}
    if part in ("overview", "access"):
        # What waits for the office, the files nobody at the client opened yet, soonest to leave first, for the office
        # to call, and the client's people with their devices.
        summary = client_summary(request.user, request.membership, business)
        extra.update(summary=summary, unopened=summary["unopened"], unopened_count=summary["unopened_count"])
    readable = []
    if part == "overview" or (part == "approvals" and "approvals" in rights):
        # Among this person's rights first, so reports they may not read never fill the window.
        # Without the reports whose file left after its 30 days: their page answers 410 and an approval cannot name
        # them.
        recent = (
            Version.objects.filter(
                status="published", document__purged_at__isnull=True, deliverable__right__in=rights
            )
            .select_related("deliverable")
            .order_by("-published_at")[:40]
        )
        readable = readable_versions(request.user, request.membership, recent)
        extra["latest"] = readable[:5]
    if "reports" in rights and part in ("overview", "numbers"):
        # The client's months as the office entered them or its systems sent them, newest first.
        # By month or by quarter, as the office set the client: the rows and the form of that kind.
        from apps.numbers.kpis import recent_months, recent_quarters
        from apps.numbers.models import MonthFigures
        from apps.numbers.services import quarterly

        by_quarter = quarterly()
        extra["quarterly"] = by_quarter
        if part == "numbers":
            rows = (
                MonthFigures.objects.filter(month__contains="-Q")
                if by_quarter
                else MonthFigures.objects.exclude(month__contains="-Q")
            )
            extra.update(
                figures=list(rows.order_by("-month")[:6]),
                months=(recent_quarters if by_quarter else recent_months)(timezone.localdate()),
            )
    if part in ("dates", "asked"):
        from apps.obligations.services import office_reminders

        extra["reminders"] = office_reminders()
    if part == "dates":
        from apps.obligations.services import DONE, PAYMENTS, payment, visible

        deadlines = list(visible(rights).exclude(status__in=DONE).order_by("due_at")[:12])
        for item in deadlines:
            item.payment = payment(item)
        extra["deadlines"] = deadlines
        # The payments this person may add: ΦΜΥ and ΕΦΚΑ tell the payroll.
        extra["payment_kinds"] = [
            (key, name)
            for key, (name, _payee) in PAYMENTS.items()
            if "payroll" in rights or key not in {"fmy", "efka"}
        ]
    if part == "asked":
        from apps.obligations.document_requests import current as asked

        extra["requests"] = asked(rights, closed=5)  # the documents asked for, and the last ones closed
    if part == "approvals" and "approvals" in rights:
        # What the client is asked to approve, still waiting first; who may approve: the client's people with the
        # right. Only what the office follows: an approval the client's people asked of each other stays theirs. The
        # waiting ones are picked apart from the settled ones, so many settled since never hide one waiting.
        from apps.approvals.services import AUTHORITIES, followed_approvals

        from apps.approvals.services import with_reports

        followed = followed_approvals(request.user, request.membership)
        extra.update(
            approvals=with_reports(
                visible_approvals(request.user, followed.filter(decision="pending"), limit=8)
                + visible_approvals(request.user, followed.exclude(decision="pending"), limit=4)
            ),
            approvers=[
                m
                for m in Membership.objects.filter(active=True)
                .exclude(role__in=OFFICE)
                .select_related("person")
                .order_by("created_at")
                if "approvals" in m.rights
            ],
            authorities=AUTHORITIES,
            periods=period_choices(),
            files=[v for v in readable if v.document_id][:12],
        )
        for item in extra[
            "approvals"
        ]:  # the client's words with a decision, a rejection's reason above all (e2e j05)
            item.comment = (
                decrypt_text(item.comment_enc, "approval-comment", business_id, item.id)
                if item.decided_at
                else ""
            )
    if part == "approvals" and "decisions" in rights:
        from django.db.models import F  # waiting for the client first, then the latest confirmed

        extra["decisions"] = list(
            Decision.objects.order_by(F("confirmed_at").desc(nulls_first=True), "-created_at")[:6]
        )
    if part == "news":
        extra["updates"] = list(UpdateItem.objects.order_by("-created_at")[:6])
        for item in extra["updates"]:  # past its date the client no longer sees it
            item.expired = bool(item.expires_at and item.expires_at <= timezone.now())
    if part == "access" and request.membership.role == "admin":
        # Who of the office handles this client, with which rights: an administrator takes the client from someone, the
        # assistant included, or narrows their rights here (OFFICE_API.md).
        from apps.businesses.models import FirmStaff

        from apps.businesses.services import access_seen

        here = {m.person_id: m for m in Membership.objects.filter(role__in=OFFICE, active=True)}
        extra["staff_access"] = [
            {
                "staff": s,
                "member": here.get(s.person_id),
                "rights": sorted(RIGHTS),
                "seen": access_seen(here.get(s.person_id)),
            }
            for s in FirmStaff.objects.filter(firm_id=business.firm_id, active=True)
            .exclude(person=request.user)
            .select_related("person")
            .order_by("created_at")
        ]
        from datetime import timedelta
        from apps.audit.activity import DEFAULT_DAYS, REFUSED, day

        today = (
            timezone.localdate()
        )  # «Εξαγωγή δραστηριότητας», administrators only; after a refusal, why and their days
        extra["activity_days"] = (
            day(request.GET.get("since")) or today - timedelta(days=DEFAULT_DAYS),
            day(request.GET.get("until")) or today,
            today,
        )
        extra["activity_refused"] = REFUSED.get(request.GET.get("activity"))
    section = "client" if part == "overview" else f"client_{part}"
    return render(request, "office_client.html", context(request, business_id, section, **extra))


@endpoint("office_client", office=True)
def office_client(request, business_id):
    return _office_page(request, business_id, "overview")


@endpoint("office_numbers", office=True, right="reports")
def office_numbers(request, business_id):
    return _office_page(request, business_id, "numbers")


@endpoint("office_dates", office=True, right="tasks")
def office_dates(request, business_id):
    return _office_page(request, business_id, "dates")


@endpoint("office_asked", office=True, right="tasks")
def office_asked(request, business_id):
    return _office_page(request, business_id, "asked")


@endpoint("office_approvals", office=True)
def office_approvals(request, business_id):
    """Approvals and decisions on one page: someone with neither right has no such page."""
    if not {"approvals", "decisions"} & set(request.membership.rights):
        raise Http404
    return _office_page(request, business_id, "approvals")


@endpoint("office_news", office=True, right="updates")
def office_news(request, business_id):
    return _office_page(request, business_id, "news")


@endpoint("office_access", office=True)
def office_access(request, business_id):
    return _office_page(request, business_id, "access")


@endpoint("office_reminders", office=True)
def office_reminders(request, business_id):
    """«Αποστολές»: every notice once, to the client and to the office, with how each channel fared."""
    from apps.notifications.display import grouped

    office_people = set(Membership.objects.filter(role__in=OFFICE).values_list("person_id", flat=True))
    notices = grouped(
        Notification.objects.select_related("recipient").order_by("-created_at", "-id")[:600], office_people
    )
    from core.policy import opens_people

    if not opens_people(request.membership):
        # A security notice's words and people are for whoever opens «Άνθρωποι & συσκευές» (an administrator with the
        # people right there): the rest of the office sees only that one went and how it fared.
        from apps.notifications.security import HIDDEN

        for notice in (n for n in notices if n["security"]):
            notice.update(text=HIDDEN, people=[])
    return render(
        request,
        "office_reminders.html",
        context(
            request,
            business_id,
            "reminders",
            to_client=[n for n in notices if not n["office"]],
            to_office=[n for n in notices if n["office"]],
        ),
    )


@endpoint("run_reminders", methods=("POST",), office=True)
def run_reminders(request, business_id):
    from apps.obligations.services import reminders

    # Made, not sent: they go with the other notices, outside quiet hours; only those someone was given count.
    made = reminders()
    # None made says only that: nothing due, or nobody left who may be told.
    words = (
        "Ετοιμάστηκε 1 υπενθύμιση."
        if made == 1
        else f"Ετοιμάστηκαν {made} υπενθυμίσεις."
        if made
        else "Δεν ετοιμάστηκε καμία νέα υπενθύμιση."
    )
    if made:
        words += " Φεύγουν με τις υπόλοιπες ειδοποιήσεις, εκτός ωρών ησυχίας."
    return JsonResponse({"scheduled": made, "message": words})


@endpoint("office_admin", office=True, owner=True)
def office_admin(request, business_id):
    from django.db.models import Count
    from apps.accounts.services import DEVICE_LIMIT, LINK_LIFETIME
    from apps.documents.services import FOLDER_DAYS
    from apps.relay.services import DEADLINE
    from core.templatetags.labels import RIGHT

    flags, _ = BusinessSettings.objects.get_or_create()
    jobs = list(AIJob.objects.order_by("-created_at")[:30])
    counts = dict(AIJob.objects.values_list("status").annotate(n=Count("id")))
    rules = {
        "devices": DEVICE_LIMIT,
        "link_days": LINK_LIFETIME.days,
        "relay_days": DEADLINE.days,
        "folder_days": FOLDER_DAYS,
        "relay_on": settings.RELAY_PURGE,
    }
    return render(
        request,
        "office_admin.html",
        context(
            request,
            business_id,
            "admin",
            flags=flags,
            switches_seen=switches_seen(flags),
            rules=rules,
            knowledge=KnowledgeItem.objects.filter(approved=True).order_by("-updated_at"),
            topics=AutoAnswerTopic.objects.order_by("name"),
            rights=[(right, RIGHT[right]) for right in sorted(RIGHTS, key=list(RIGHT).index)],
            jobs=jobs,
            job_counts={
                "waiting": counts.get("queued", 0) + counts.get("leased", 0),
                "failed": counts.get("failed", 0),
            },
        ),
    )


SWITCHES = ("read_only", "downloads_paused", "ai_paused", "voice_replies")


def switches_seen(flags):
    """What the «Λειτουργία του χώρου» form showed when its page was made: the four switches and the channels. The
    form sends it back, and one that no longer matches was opened before another administrator's change."""
    return (
        "".join("1" if getattr(flags, field) else "0" for field in SWITCHES)
        + ":"
        + ",".join(sorted(flags.channels or []))
    )


@endpoint("security_settings", methods=("POST",), office=True, owner=True, write=False)
def security_settings(request, business_id):
    data = input_data(request)
    flags, _ = BusinessSettings.objects.get_or_create()
    # The page's form sends every switch as its page showed it, so one drawn before another administrator's change
    # put each of them back, «Μόνο ανάγνωση» among them. Under the client's
    # lock: a form that saw other settings changes nothing. A call that names only the switch it changes sends no
    # `seen` and is taken as before.
    if data.get("seen") is not None and data.get("seen") != switches_seen(flags):
        raise DomainError(
            "settings_changed",
            "Οι ρυθμίσεις άλλαξαν στο μεταξύ από άλλον διαχειριστή. Ανανεώστε τη σελίδα και δοκιμάστε ξανά.",
            409,
        )
    for field in SWITCHES:
        # A switch on the page sends a hidden "false" and, when ticked, "true" after it: the last one counts.
        value = data[field][-1] if isinstance(data.get(field), list) and data[field] else data.get(field)
        if field in data:
            setattr(flags, field, value in (True, "true", "1", "on"))
    if "channels" in data:
        from apps.notifications.services import BUSINESS_CHANNELS

        values = (
            data["channels"] if isinstance(data["channels"], list) else text(data["channels"], 200).split(",")
        )
        values = [v.strip() for v in values if isinstance(v, str) and v.strip()]
        if not values or not set(values) <= BUSINESS_CHANNELS:
            raise DomainError("invalid_channels")
        flags.channels = sorted(set(values))
    flags.save()
    record("security.changed", flags.id, request.user)
    return respond(
        request,
        {"saved": True},
        deep_link(business_id, "office/admin/"),
        message="Οι ρυθμίσεις αποθηκεύτηκαν.",
    )


@endpoint("knowledge_create", methods=("POST",), office=True, owner=True)
def knowledge_create(request, business_id):
    from apps.ai_jobs.services import DRAFT_SOURCE_LIMIT
    from core.sending import sending, sent_before

    data = input_data(request)
    key, asked = sending(request, "knowledge", ("title", "body"))
    item = sent_before(KnowledgeItem, key, asked)  # the same form again: the answer it already added
    new = item is None
    if new:
        item = KnowledgeItem(
            title=text(data["title"], 180),
            approved=True,
            approved_by=request.user,
            send_key=key,
            send_digest=asked,
        )
        body = text(data["body"], DRAFT_SOURCE_LIMIT, "body_too_long")  # all of it is what a draft reads
        item.business_id = business_id
        item.body_enc = encrypt_text(body, "knowledge", business_id, item.id)
        item.save()
        record("knowledge.approved", item.id, request.user)
    return respond(
        request, {"id": str(item.id)}, deep_link(business_id, "office/admin/"), 201 if new else 200
    )


@endpoint("knowledge_withdraw", methods=("POST",), office=True, owner=True)
def knowledge_withdraw(request, business_id, object_id):
    """An answer that is wrong or out of date stops feeding drafts: a draft or automatic answer already built on it
    can no longer be sent (its sources are checked at claim and at sending). Its text goes with it."""
    item = KnowledgeItem.objects.select_for_update().filter(id=object_id, approved=True).first()
    if not item:
        raise Http404
    item.approved = False
    item.body_enc = b""
    item.save(update_fields=["approved", "body_enc", "updated_at"])
    record("knowledge.withdrawn", item.id, request.user)
    return respond(
        request,
        {"withdrawn": True},
        deep_link(business_id, "office/admin/"),
        message="Η απάντηση αποσύρθηκε.",
    )


@endpoint("topic_policy", methods=("POST",), office=True, owner=True)
def topic_policy(request, business_id):
    data = input_data(request)
    rights = data.get("rights", [])
    if isinstance(rights, str):
        rights = [v for v in rights.split(",") if v]
    if not set(rights) <= RIGHTS:
        raise DomainError("invalid_rights")
    item, _ = AutoAnswerTopic.objects.update_or_create(
        name=text(data["name"], 100),
        defaults={"enabled": data.get("enabled") in (True, "true", "on"), "rights": rights},
    )
    record("auto_answer.policy_changed", item.id, request.user)
    return respond(request, {"id": str(item.id)}, deep_link(business_id, "office/admin/"))


@endpoint("update_create", methods=("POST",), office=True, right="updates")
def update_create(request, business_id):
    from apps.updates.services import create_item
    from core.sending import sending, sent_before

    data = input_data(request)
    sent = sending(request, "update", ("kind", "title", "body", "source_url", "kads", "expires_at"))
    item = sent_before(UpdateItem, *sent)  # the same form again: the update it already made, checked once
    new = item is None
    if new:
        if isinstance(data.get("kads"), str):
            data["kads"] = [x.strip() for x in data["kads"].split(",") if x.strip()]
        item = create_item(request.user, data, sent)
    return respond(
        request,
        {"id": str(item.id), "status": item.status},
        deep_link(business_id, "office/news/"),
        201 if new else 200,
        "Η ενημέρωση ελέγχεται τώρα· ο πελάτης τη βλέπει μόλις βρεθεί ότι αφορά τους ΚΑΔ του.",
    )


@endpoint("decision_create", methods=("POST",), office=True, right="decisions")
def decision_create(request, business_id):
    from core.sending import sending, sent_before

    data = input_data(request)
    key, asked = sending(request, "decision", ("title", "proposal"))
    item = sent_before(Decision, key, asked)  # the same form again: the proposal it already sent, told once
    new = item is None
    if new:
        item = Decision(title=text(data["title"], 220), send_key=key, send_digest=asked)
        item.business_id = business_id
        proposal = text(
            data["proposal"], 10000, "proposal_too_long"
        )  # kept whole or refused, as every typed text
        item.proposal_enc = encrypt_text(proposal, "decision", business_id, item.id)
        item.save()
        record("decision.proposed", item.id, request.user)
        from apps.notifications.services import notify_owners

        # Under the key of today's reminder, so the sweep's reminder minutes later is the same notice.
        notify_owners(
            f"decision:{item.id}:v{item.version}:{timezone.localdate().isoformat()}",
            "Διαβάστε την πρόταση του γραφείου και επιβεβαιώστε αν συμφωνείτε.",
            deep_link(business_id, f"business/#decision-{item.id}"),
            "decisions",
        )
    return respond(
        request,
        {"id": str(item.id)},
        deep_link(business_id, "office/approvals/#decisions"),
        201 if new else 200,
        "Η πρόταση στάλθηκε στον ιδιοκτήτη και τους εκπροσώπους του πελάτη.",
    )


def _approval_asked(request, business_id, item, status):
    """What the form is told. The same form again (`status` 200) is answered with the request it made as that stands
    now: one that has ended since is not said to have been sent for approval."""
    from apps.approvals.services import replaced

    back = "office/approvals/" if request.membership.role in OFFICE else f"business/#approval-{item.id}"
    words = f"Το αίτημα στάλθηκε για έγκριση ({item.approver.email})."
    if status == 200 and item.decision != "pending":
        words = {
            "approved": "Το αίτημα αυτό είχε ήδη σταλεί και εγκρίθηκε.",
            "rejected": "Το αίτημα αυτό είχε ήδη σταλεί και απορρίφθηκε.",
        }.get(
            item.decision,
            "Το αίτημα αυτό είχε ήδη σταλεί και έκλεισε, γιατί η αναφορά του αντικαταστάθηκε από νεότερη έκδοση. "
            "Ζητήστε έγκριση για τη νέα έκδοση."
            if replaced(item)
            else "Το αίτημα αυτό είχε ήδη σταλεί και έκλεισε χωρίς απάντηση. Για νέο αίτημα ανανεώστε τη σελίδα.",
        )
    return respond(
        request,
        {"id": str(item.id), "decision": item.decision},
        deep_link(business_id, back),
        status,
        words,
    )


@endpoint("approval_create", methods=("POST",), right="approvals")
def approval_create(request, business_id):
    from core.sending import sending, sent_before

    data = input_data(request)
    key, asked = sending(
        request,
        "approval",
        ("kind", "title", "approver", "description", "document_id", "authority", "period"),
    )
    prior = sent_before(Approval, key, asked)
    if prior:  # the same form again after a lost answer: the request it already made, its approver told once
        return _approval_asked(request, business_id, prior, 200)
    target = Membership.objects.filter(person_id=data.get("approver"), active=True).first()
    if not target or "approvals" not in target.rights:
        raise DomainError("invalid_approver")
    kind = data.get("kind", "internal")
    if kind not in {"internal", "office_prepared"}:
        raise DomainError("invalid_approval_kind")
    if kind == "office_prepared":
        membership_for(request.user, office=True)
    document = None
    if data.get("document_id"):
        from apps.documents.services import accessible_document

        document = accessible_document(request.user, data["document_id"])
        if document.right not in target.rights:
            raise DomainError("approver_file_right_required", status=403)
        # Only a client's own upload is asked about before publication: the office's files and generated media wait
        # for their checks.
        if (kind == "office_prepared" or document.source != "client") and not document.published:
            raise DomainError("publish_office_document_first", status=409)
    from apps.approvals.services import current_report

    item = Approval(
        kind=kind,
        title=text(data["title"], 220),
        requested_by=request.user,
        approver=target.person,
        document=document,
        report=current_report(document),  # the version asked about, refused once another replaced it
        send_key=key,
        send_digest=asked,
    )
    from datetime import timedelta
    from apps.obligations.services import next_working_reminder

    # The notice below is the first; reminders start on the next working day.
    item.business_id = business_id
    item.next_reminder_at = next_working_reminder(timezone.now() + timedelta(days=1))
    item.description_enc = encrypt_text(
        text(data.get("description", ""), 10000, "description_too_long"), "approval", business_id, item.id
    )
    if data.get("authority"):
        from apps.approvals.services import make_authorisation

        make_authorisation(
            item, Business.objects.get(id=business_id), data["authority"], data.get("period", "")
        )
    item.save()
    from apps.approvals.services import check_approver

    check_approver(item, target)
    from apps.notifications.services import notify

    notify(
        target.person,
        f"approval:{item.id}:v{item.version}:initial",
        "Ελέγξτε το αίτημα και επιλέξτε έγκριση ή απόρριψη.",
        deep_link(business_id, f"business/#approval-{item.id}"),
    )
    return _approval_asked(request, business_id, item, 201)


@endpoint("office_alerts", office=True)
def office_alerts(request, business_id):
    from apps.businesses.models import OfficeAlert
    from apps.businesses.services import ALERT_ACTIONS, alert_subject_name, visible_alerts

    # Only alerts whose subject this person's rights already open (the same rule as the subject's own page).
    from core.templatetags.labels import ALERT_GROUPS, alert_guide

    alerts = visible_alerts(
        request.membership, OfficeAlert.objects.filter(resolved_at__isnull=True).order_by("created_at")
    )
    for alert in alerts:
        alert.actions = sorted(ALERT_ACTIONS.get(alert.kind, ()))
        alert.subject_name = alert_subject_name(alert)
        alert.guide = alert_guide(alert.kind)
        alert.place = _alert_place(business_id, alert, request.membership.role == "admin")
    # Grouped by what they are about, each group shown its own way.
    order = [group for group, _ in ALERT_GROUPS]
    alerts.sort(key=lambda alert: (order.index(alert.guide["group"]), alert.created_at))
    recent = visible_alerts(
        request.membership,
        OfficeAlert.objects.filter(resolved_at__isnull=False).order_by("-resolved_at")[:50],
    )[:20]
    return render(
        request, "office_alerts.html", context(request, business_id, "alerts", alerts=alerts, recent=recent)
    )


def _alert_place(business_id, alert, admin):
    """Where the office deals with what an alert is about: the delivery, the deadline, or the people page (an
    administrator's)."""
    if alert.subject_kind == "submission":
        return {
            "path": deep_link(business_id, f"office/publish/{alert.subject_id}/"),
            "label": "Άνοιγμα της αναφοράς",
        }
    if alert.subject_kind == "obligation":
        return {
            "path": deep_link(business_id, f"obligations/{alert.subject_id}/"),
            "label": "Άνοιγμα της προθεσμίας",
        }
    if alert.subject_kind in {"device", "membership", "invitation"} and admin:
        return {"path": deep_link(business_id, "people/"), "label": "Άνθρωποι & συσκευές"}
    return None


@endpoint("alert_action", methods=("POST",), office=True)
def alert_action(request, business_id, object_id):
    from apps.businesses.services import act_on_alert

    data = input_data(request)
    alert = act_on_alert(request.user, object_id, data.get("action", ""), data.get("note", ""))
    return respond(request, {"resolution": alert.resolution}, deep_link(business_id, "office/alerts/"))


@endpoint("audit_verify", office=True)
def audit_verify(request, business_id):
    from apps.audit.services import verify_chain

    return JsonResponse(verify_chain())


@endpoint("obligation_create", methods=("POST",), office=True, right="tasks")
def obligation_create(request, business_id):
    """A deadline for the client, or a payment with its amount and code to copy into e-banking.
    A payment needs no instructions of its own: the standard words say what to do. ΦΜΥ and ΕΦΚΑ tell the payroll, so
    only someone with the payroll right adds them, and only the client's people with it see them. One already past is
    refused. Carries a form send-code so retrying after a lost answer does not duplicate."""
    import hashlib
    import json
    from apps.obligations.services import create_obligation

    data = input_data(request)
    ref = str(data.get("client_reference") or "").strip()
    asked = {
        name: str(data.get(name) or "")
        for name in ("category", "title", "amount", "due_date", "due_at", "code", "action_text", "reminders")
    }
    key = (
        "form:"
        + hashlib.sha256(json.dumps([request.user.pk, ref, asked], ensure_ascii=False).encode()).hexdigest()
        if ref
        else ""
    )
    item, new = create_obligation(data, request.user, request.membership.rights, key=key, future_only=True)
    return respond(
        request,
        {"id": str(item.id)},
        deep_link(business_id, "office/dates/"),
        201 if new else 200,
        "Η πληρωμή προστέθηκε και ο πελάτης ειδοποιήθηκε."
        if item.category
        else "Η προθεσμία προστέθηκε και ο πελάτης ειδοποιήθηκε.",
    )


@endpoint("office_figures", methods=("POST",), office=True, right="reports")
def office_figures(request, business_id):
    """A month's income and expenses from the office's form, or «Οριστικά» on a month already there; or the client's
    numbers set by month or by quarter."""
    from apps.numbers.services import finalize_month, save_month, set_figures_period
    from core.templatetags.labels import period_label

    data = input_data(request)
    if data.get("action") == "period":
        value, _ = set_figures_period(data.get("figures_period"), request.user)
        return respond(
            request,
            {"figures_period": value},
            deep_link(business_id, "office/numbers/"),
            200,
            "Τα νούμερα του πελάτη είναι πλέον ανά τρίμηνο."
            if value == "quarter"
            else "Τα νούμερα του πελάτη είναι πλέον ανά μήνα.",
        )
    if data.get("action") == "finalize":
        item = finalize_month(data.get("month"), request.user, data.get("seen"))
        message = f"{period_label(item.month)}: πλέον οριστικά."
    else:
        item, _ = save_month(data, request.user)
        message = f"Αποθηκεύτηκαν τα νούμερα του {period_label(item.month)}{' ως οριστικά' if item.final else ' ως προσωρινά'}."
    return respond(
        request,
        {"month": item.month, "final": item.final},
        deep_link(business_id, "office/numbers/"),
        201,
        message,
    )


def _on_calendar(business_id, line):
    """The first page with its calendar open on the day a requested document stands on (apps/obligations/agenda.py)."""
    from apps.obligations.agenda import stands_on

    day = stands_on(line.request.due_at, timezone.localdate())
    return deep_link(business_id, f"?day={day:%Y-%m-%d}#calendar")


@endpoint("request_files", methods=("POST",), right="documents", files=MAX_FILES_PER_SEND)
def request_files(request, business_id, object_id):
    """Files the client sends for one document the office asked for: ordinary client files, checked for viruses."""
    from apps.obligations.document_requests import send_files

    files = request.FILES.getlist("file")
    line = send_files(request.user, object_id, files, request.POST.get("revision"))
    again = len(files) - line.added
    if not line.added:
        said = "Το γραφείο έχει ήδη αυτό το αρχείο. Δεν δημιουργήθηκε δεύτερο αντίγραφο."
        if len(files) > 1:
            said = "Το γραφείο έχει ήδη αυτά τα αρχεία. Δεν δημιουργήθηκαν δεύτερα αντίγραφα."
    elif line.added == 1:
        said = "Το αρχείο στάλθηκε στο γραφείο. Ελέγχεται για ιούς πριν το ανοίξει."
    else:
        said = f"Στάλθηκαν {line.added} αρχεία στο γραφείο. Ελέγχονται για ιούς πριν τα ανοίξει."
    if line.added and again:
        said += " Όσα είχαν ήδη σταλεί δεν στάλθηκαν ξανά."
    return respond(
        request,
        {"id": str(line.id), "status": line.status, "added": line.added, "already_there": again},
        _on_calendar(business_id, line),
        201 if line.added else 200,
        said,
    )


@endpoint("request_missing", methods=("POST",), right="tasks")
def request_missing(request, business_id, object_id):
    """«Δεν υπάρχει» for one document the office asked for, with the client's note if any."""
    from apps.obligations.document_requests import say_missing

    data = input_data(request)
    line = say_missing(request.user, object_id, data.get("note", ""), data.get("revision"))
    return respond(
        request,
        {"id": str(line.id), "status": line.status},
        _on_calendar(business_id, line),
        200,
        "Καταγράφηκε ότι δεν υπάρχει. Το γραφείο θα το δει.",
    )


@endpoint("request_create", methods=("POST",), office=True, right="tasks")
def request_create(request, business_id):
    """Documents the office asks the client for, one on each line of its form, with an optional period, note and due
    date. The client's people with the tasks right are told once. The form's own reference makes a retry after a lost
    answer the same request; "form:" keeps it apart from the names the office's automation gives, which may
    not begin with it. The name is a digest of who sent it, the whole reference and what it asks: another person's
    form, or the same form changed, is never answered with a request it did not make."""
    import hashlib
    import json
    from apps.obligations.document_requests import ask

    data = input_data(request)
    ref = str(data.get("client_reference") or "")
    asked = {
        name: str(data.get(name) or "")
        for name in ("lines", "period", "note", "due_date", "due_at", "reminders")
    }
    key = (
        "form:"
        + hashlib.sha256(json.dumps([request.user.pk, ref, asked], ensure_ascii=False).encode()).hexdigest()
        if ref
        else ""
    )
    from apps.obligations.document_requests import told

    item, lines, _new = ask(data, request.user, key)
    # Nobody there to tell yet (no one activated, or no one with the tasks right): said so, not «ειδοποιήθηκε».
    words = (
        "Το αίτημα στάλθηκε και ο πελάτης ειδοποιήθηκε."
        if told()
        else "Το αίτημα καταχωρίστηκε. Δεν ειδοποιήθηκε κανείς ακόμη: θα το δει όποιος στον πελάτη έχει τις εκκρεμότητες, μόλις συνδεθεί."
    )
    return respond(
        request,
        {"id": str(item.id), "lines": [str(line.id) for line in lines]},
        deep_link(business_id, "office/asked/"),
        201,
        words,
    )


@endpoint("request_line", methods=("POST",), office=True, right="tasks")
def request_line_act(request, business_id, object_id):
    """The office closes one document asked for, having the client's answer («Κλείσιμο») or needing it no longer
    («Δεν χρειάζεται πια»: nothing is received), or opens it again for the client. The answer says which."""
    from apps.obligations.document_requests import settle

    data = input_data(request)
    line = settle(request.user, object_id, data.get("action"), data.get("revision"))
    words = (
        "Το έγγραφο άνοιξε ξανά για τον πελάτη."
        if line.status != "closed"
        else "Το έγγραφο έκλεισε: το γραφείο δεν το χρειάζεται πια."
        if line.closed_as == "dropped"
        else "Το έγγραφο έκλεισε."
    )
    return respond(
        request,
        {"id": str(line.id), "status": line.status, "closed_as": line.closed_as or None},
        deep_link(business_id, "office/asked/"),
        200,
        words,
    )
