import hashlib
import hmac
from django.conf import settings
from django.utils import timezone
from core.policy import OFFICE, membership_for
from core.errors import DomainError
from core.runtime import decrypt_text, encrypt_text
from apps.audit.services import record
from .models import Approval

AUTHORITIES = {
    "efka": "e-ΕΦΚΑ",
    "ergani": "ΕΡΓΑΝΗ",
    "taxisnet": "ΑΑΔΕ (TAXISnet)",
    "mydata": "ΑΑΔΕ (myDATA)",
    "other": "άλλη αρχή, όπως περιγράφεται",
}


def authorisation_text(business, title, authority, period):
    """The exact words a client agrees to. The same filing always reads the same, so its digest is stable."""
    office = settings.INSTALLATION["legal_name"] or business.firm.name
    return (
        f"Εξουσιοδοτώ το γραφείο «{office}» να υποβάλει, για λογαριασμό της επιχείρησης «{business.name}» "
        f"(ΑΦΜ {business.afm}), την υποβολή «{title}» προς: {AUTHORITIES[authority]}, για την περίοδο {period}, "
        "όπως μου παρουσιάστηκε, και μόνο αυτή."
    )


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def make_authorisation(item, business, authority, period):
    """Before the approval is saved: an office-prepared approval becomes a filing authorisation."""
    from core.validation import period as valid_period

    if item.kind != "office_prepared" or authority not in AUTHORITIES:
        raise DomainError("invalid_authority")
    item.authority, item.period = authority, valid_period(period)
    text = authorisation_text(business, item.title, authority, item.period)
    item.authorisation_digest = digest(text)
    item.authorisation_enc = encrypt_text(text, "approval-authorisation", business.id, item.id)


def authorisation(item):
    """The stored words of a filing authorisation, refused if they no longer match their digest."""
    if not item.authority:
        return ""
    text = decrypt_text(item.authorisation_enc, "approval-authorisation", item.business_id, item.id)
    if not hmac.compare_digest(digest(text), item.authorisation_digest):
        raise DomainError(
            "approval_text_changed", "Το κείμενο της εξουσιοδότησης άλλαξε. Ανανεώστε τη σελίδα.", 409
        )
    return text


REPLACED = (
    "Η αναφορά αυτή αντικαταστάθηκε από νεότερη έκδοση. Η έγκριση ζητείται για την τρέχουσα έκδοση: ανανεώστε τη "
    "σελίδα."
)


def report_version(document_id):
    """The report version a file was published as, None for a file that is no report."""
    from apps.publishing.models import Version

    if not document_id:
        return None
    return Version.objects.filter(document_id=document_id).order_by("-number").first()


def current_report(document):
    """For a new approval about `document`: the report version it asks about, None when the file is no report. A
    version another one has replaced is refused: the office asked the client to agree to last month's figures after
    correcting them."""
    version = report_version(document.id) if document else None
    if version and version.status != "published":
        raise DomainError("approval_report_replaced", REPLACED, 409)
    return version


def reviewed(item):
    """The report version an approval is about: the one it was asked for, or, for an approval from before they were
    kept together, the version its file was published as."""
    if item.report_id:
        from apps.publishing.models import Version

        return Version.objects.filter(id=item.report_id).first()
    return report_version(item.document_id)


def replaced(item, report=None):
    """Whether an approval is about a report version another has replaced. One check for the answer (decide), the
    sweep before its reminders (retire_stale) and a notice that waited (notifications.should_cancel): an approval
    asked before requests kept their version stayed pending through the upgrade, was reminded every working day and
    its notices stayed to be sent, while the answer itself was refused. `report`:
    its version, when the caller has read it."""
    report = report or reviewed(item)
    return bool(report and report.status == "superseded")


def with_reports(items):
    """The approvals as a list, each with `reviewed` (its report version, None when it is about no report) and
    `replaced` (another version took that one's place before an answer), read once for them all: the page names the
    version beside the request, for the client and for the office."""
    from apps.publishing.models import Version

    items = list(items)
    bound = {v.id: v for v in Version.objects.filter(id__in=[i.report_id for i in items if i.report_id])}
    loose = {
        v.document_id: v
        for v in Version.objects.filter(
            document_id__in=[i.document_id for i in items if i.document_id and not i.report_id]
        ).order_by("number")
    }
    for item in items:
        item.reviewed = bound.get(item.report_id) if item.report_id else loose.get(item.document_id)
        item.replaced = bool(
            item.reviewed
            and item.reviewed.status == "superseded"
            and item.decision in {"pending", "cancelled"}
        )
    return items


ENDED_NOTICE = (
    "Ένα αίτημα έγκρισης έκλεισε γιατί η αναφορά του αντικαταστάθηκε. Ζητήστε ξανά έγκριση για τη νέα έκδοση."
)


def tell_ended(ended, version_id, business_id):
    """The office members who follow the approvals just ended, told once per report version (`version_id`: the one
    now current): they ask again for that version themselves. The notice names no content, as every notice."""
    from apps.notifications.services import notify_office
    from core.validation import deep_link

    notify_office(
        f"approval-ended:{version_id}",
        ENDED_NOTICE,
        deep_link(business_id, "office/approvals/"),
        lambda member: (
            "approvals" in member.rights
            and visible_approvals(
                member.person,
                followed_approvals(member.person, member).filter(id__in=[a.id for a in ended]),
            ).exists()
        ),
    )


def retire_stale():
    """Inside a business's tenant context, under its write lock, in every sweep before the approvals' reminders: an
    approval that still waits on a report version another has replaced ends, and the office is told, as when the new
    version was published. Nothing leaves one waiting now (retire_replaced, at the publication); this is for one
    asked before requests kept their version, whose report was replaced under the version before, and for any that
    should ever be left. Returns how many ended."""
    from apps.publishing.models import Version

    ended = retire_replaced()
    by_report = {}
    for item in ended:
        report = reviewed(item)
        by_report.setdefault(report.deliverable_id, (report, []))[1].append(item)
    for deliverable_id, (report, items) in by_report.items():
        current = (
            Version.objects.filter(deliverable_id=deliverable_id, status="published")
            .order_by("-number")
            .first()
        )
        tell_ended(items, (current or report).id, report.business_id)
    return len(ended)


def retire_replaced(deliverable_id=None):
    """Inside a business's tenant context, under its write lock, when a report is published in the place of another:
    an approval still waiting on an earlier version of it ends here, so nobody agrees to a report that is no longer
    the current one and no reminder asks for it. Nothing agreed or refused before is touched, and no consent moves to
    the new version: the office asks for that one itself. Without a report
    (`deliverable_id`), of every report of the client: the versions another has replaced (retire_stale). Returns those
    ended."""
    from django.db.models import Q
    from apps.publishing.models import Version

    earlier = (
        Version.objects.filter(status="superseded")
        if deliverable_id is None
        else Version.objects.filter(deliverable_id=deliverable_id).exclude(status="published")
    )
    waiting = (
        Approval.objects.select_for_update(of=("self",))
        .filter(decision="pending")
        .filter(
            Q(report_id__in=earlier.values("id"))
            | Q(report__isnull=True, document_id__in=earlier.values("document_id"))
        )
    )
    ended = []
    for item in waiting.order_by("id"):
        item.decision, item.decided_at = "cancelled", timezone.now()
        item.save(update_fields=["decision", "decided_at", "updated_at"])
        record("approval.cancelled", item.id, None, {"reason": "report_replaced"}, "system")
        ended.append(item)
    return ended


def reachable(item, person=None):
    """Whether `person` (by default the approver) can open the approval's file now, by the rule for opening it: the
    file's right, the message it was sent in, not withdrawn (an unpublished file is open to its approver)."""
    from django.http import Http404
    from apps.documents.services import accessible_document

    try:
        accessible_document(person or item.approver, item.document_id, clean=False, purged_ok=True)
    except (Http404, DomainError):
        return False
    return True


def decidable(item):
    """Whether the approver can still decide: the approvals right in an active membership, and the file, if any."""
    from django.http import Http404

    try:
        membership_for(item.approver, "approvals")
    except (Http404, DomainError):
        return False
    return not item.document_id or reachable(item)


def followed_approvals(user, member):
    """The approvals a person follows: those they decide or asked for. The office also follows whatever the office
    asked, whoever in it asked, so it sees the answer; the client's own approvals between its people stay theirs."""
    from django.db.models import Q

    mine = Q(approver=user) | Q(requested_by=user)
    return Approval.objects.filter(mine | Q(kind="office_prepared") if member.role in OFFICE else mine)


def visible_approvals(user, items, limit=None):
    """Those of `items` this person may see now. One about a file also needs the file, opened by this person's own
    rule. When `limit` is
    given, stops after collecting that many newest visible approvals instead of walking all history."""
    opens = {}  # whether this person opens each file, checked once per file

    def opened(item):
        if item.document_id not in opens:
            opens[item.document_id] = reachable(item, user)
        return opens[item.document_id]

    ordered = items.select_related("approver").order_by("-created_at")
    if limit is not None:
        chosen = []
        for item in ordered.iterator(chunk_size=max(limit * 2, 20)):
            if not item.document_id or opened(item):
                chosen.append(item)
                if len(chosen) >= limit:
                    break
        return chosen
    ids = [item.id for item in ordered if not item.document_id or opened(item)]
    return Approval.objects.filter(id__in=ids).select_related("approver").order_by("-created_at")


def check_approver(item, target):
    """In the creating transaction, after the approval is saved and before anyone is told: its approver opens its file
    by the full rule (the approval itself admits them to an unpublished file), and a filing authorisation is agreed to
    by the client, never by the office."""
    if item.authority and target.role in OFFICE:
        raise DomainError("client_approver_required", "Την εξουσιοδότηση υποβολής τη δίνει ο πελάτης.", 403)
    if item.document_id and not reachable(item):
        raise DomainError("approver_file_right_required", status=403)


def cancel_unreachable(reason, documents=None):
    """Inside a business's tenant context, under its write lock. A pending approval its approver can no longer decide
    (the file withdrawn, a right or the message's restriction removed, the membership ended) is cancelled, so it
    neither keeps the file on the server nor sends reminders."""
    pending = Approval.objects.select_for_update(of=("self",)).filter(decision="pending")
    if documents is not None:
        pending = pending.filter(document_id__in=documents)
    cancelled = 0
    for item in pending.select_related("approver").order_by("id"):
        if not decidable(item):
            item.decision, item.decided_at = "cancelled", timezone.now()
            item.save(update_fields=["decision", "decided_at", "updated_at"])
            record("approval.cancelled", item.id, None, {"reason": reason}, "system")
            cancelled += 1
    return cancelled


def decide(actor, approval_id, decision, version, comment="", shown_digest=""):
    from core.validation import text

    comment = text(comment, 4000, "comment_too_long")  # refused whole before deciding: a decision is final
    member = membership_for(actor, "approvals")
    item = Approval.objects.select_for_update().get(id=approval_id)
    if item.approver_id != actor.id:
        raise DomainError("not_approver", status=403)
    if item.authority and member.role in OFFICE:
        raise DomainError("client_approver_required", "Την εξουσιοδότηση υποβολής τη δίνει ο πελάτης.", 403)
    report = reviewed(item)
    if item.decision == "pending" and replaced(item, report):
        # Asked about a version another has replaced since: an answer to it, from an old tab or a fresh page, would
        # read as an answer about the report the client now sees.
        raise DomainError("approval_report_replaced", REPLACED, 409)
    if decision not in {"approved", "rejected"} or item.decision != "pending" or item.version != version:
        raise DomainError(
            "approval_conflict", "Το αίτημα έγκρισης άλλαξε ή έκλεισε στο μεταξύ. Ανανεώστε τη σελίδα.", 409
        )
    if item.document_id:
        # The file asked about must still be there, clean and readable by the approver at the moment of deciding.
        from apps.documents.models import Document

        doc = Document.objects.select_for_update().filter(id=item.document_id).first()
        if doc and doc.right not in member.rights:
            raise DomainError("not_approver", status=403)
        if (
            not doc or doc.withdrawn or doc.purged_at or doc.scan_state != "clean"
        ):  # purged: the relay took it
            raise DomainError("approval_document_changed", "Το αρχείο της έγκρισης άλλαξε ή αποσύρθηκε.", 409)
        if not reachable(item):
            raise DomainError("not_approver", status=403)  # e.g. the message's restriction
    if item.authority:
        authorisation(item)
        # "Συμφωνώ" counts only for the words on the approver's screen: the page sends the digest it showed.
        if decision == "approved" and not hmac.compare_digest(shown_digest or "", item.authorisation_digest):
            raise DomainError(
                "approval_text_changed", "Το κείμενο της εξουσιοδότησης άλλαξε. Ανανεώστε τη σελίδα.", 409
            )
    item.decision = decision
    item.decided_at = timezone.now()
    item.comment_enc = encrypt_text(comment, "approval-comment", item.business_id, item.id)
    item.save()
    metadata = {"kind": item.kind, "version": item.version}
    if report:  # which version of the report the answer is about
        metadata.update(report=str(report.id), report_version=report.number)
    if item.authority:
        metadata.update(authority=item.authority, period=item.period, digest=item.authorisation_digest)
    record("approval." + decision, item.id, actor, metadata)
    # The answer reaches the office, as the page tells the client; the notice names no content.
    from apps.notifications.services import notify_office
    from core.validation import deep_link

    item.office_told = notify_office(
        f"approval-decided:{item.id}",
        "Δείτε την απάντηση σε αίτημα έγκρισης.",
        deep_link(item.business_id, f"business/#approval-{item.id}"),
        lambda member: (
            "approvals" in member.rights
            and visible_approvals(
                member.person, followed_approvals(member.person, member).filter(id=item.id)
            ).exists()
        ),
    )
    # Recording an approval never files a return or moves money.
    return item
