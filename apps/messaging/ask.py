"""«Ρωτήστε το γραφείο για αυτό» (Pennylane's comment-on-the-item idea): a link under a figure, a document or an
obligation opens the message form already naming what the question is about. The text is built here from what the
reader may see now, never taken from the link, so a crafted link cannot put words in the client's mouth."""

from django.core.exceptions import ValidationError
from django.http import Http404
from django.utils import timezone
from core.errors import DomainError

LIMIT = 300


def ask_prefill(user, membership, ref):
    kind, _, rest = str(ref or "")[:LIMIT].partition(":")
    try:
        text = _about(user, membership, kind, rest)
    except (Http404, DomainError, ValidationError, ValueError):
        return ""
    return f"Ερώτηση για {text}: " if text else ""


def _about(user, membership, kind, rest):
    if kind == "document" and "documents" in membership.rights:
        from apps.documents.services import accessible_document

        return f"το έγγραφο «{accessible_document(user, rest, clean=False, purged_ok=True).name}»"
    if kind == "figure" and "reports" in membership.rights:
        from apps.numbers.models import Dataset

        dataset_id, _, label = rest.partition(":")
        dataset = (
            Dataset.objects.select_related("version__deliverable")
            .filter(
                id=dataset_id, version__status="published", version__deliverable__right__in=membership.rights
            )
            .first()
        )
        if (
            dataset
            and _readable(user, membership, dataset.version)
            and isinstance((dataset.figures or {}).get(label), dict)
        ):
            from core.templatetags.labels import period_label

            return f"«{label}» ({period_label(dataset.period)})" if dataset.period else f"«{label}»"
    if kind == "obligation" and "tasks" in membership.rights:
        from apps.obligations.services import visible

        item = visible(membership.rights).filter(id=rest).first()
        if item:
            return f"«{item.title}» (προθεσμία {timezone.localtime(item.due_at):%d/%m/%Y})"
    return ""


def about_rights(user, membership, ref):
    """The restrictions a question about `ref` keeps: whoever may not see the item does not see the question naming
    it either. An item the sender cannot see now is
    refused, never sent unrestricted."""
    kind, _, rest = str(ref or "")[:LIMIT].partition(":")
    try:
        rights = _rights(user, membership, kind, rest)
    except (Http404, DomainError, ValidationError, ValueError):
        rights = None
    if rights is None:
        raise DomainError(
            "question_subject_unavailable",
            "Το θέμα της ερώτησης δεν είναι πια διαθέσιμο. Γράψτε το μήνυμα χωρίς αυτό.",
            409,
        )
    return rights


def _rights(user, membership, kind, rest):
    if kind == "document" and "documents" in membership.rights:
        from apps.documents.services import accessible_document

        return {"documents"} | carried_rights(
            user, membership, accessible_document(user, rest, clean=False, purged_ok=True)
        )
    if kind == "figure" and "reports" in membership.rights:
        from apps.numbers.models import Dataset

        dataset = (
            Dataset.objects.select_related("version__deliverable", "version__document")
            .filter(
                id=rest.partition(":")[0],
                version__status="published",
                version__deliverable__right__in=membership.rights,
            )
            .first()
        )
        if dataset and _readable(user, membership, dataset.version):
            return {"reports", dataset.version.deliverable.right} | carried_rights(
                user, membership, dataset.version.document
            )
    if kind == "version" and "reports" in membership.rights:
        from apps.publishing.models import Version

        version = (
            Version.objects.select_related("deliverable", "document")
            .filter(id=rest, status__in=["published", "superseded"], deliverable__right__in=membership.rights)
            .first()
        )
        if version and _readable(user, membership, version):
            return {"reports", version.deliverable.right} | carried_rights(user, membership, version.document)
    if kind == "obligation" and "tasks" in membership.rights:
        from apps.obligations.services import rights_of, visible

        item = visible(membership.rights).filter(id=rest).first()
        if item:  # a question about a ΦΜΥ or ΕΦΚΑ payment stays with those who have the payroll right
            return rights_of(item)
    return None


def _readable(user, membership, version):
    from apps.publishing.services import readable_versions

    return bool(readable_versions(user, membership, [version]))


def carried_rights(user, membership, document):
    """A file's own right and the restrictions of the messages it travels in that the sender can see. A narration or
    video also keeps those of the report it speaks."""
    from apps.messaging.models import Message
    from apps.messaging.services import is_visible

    rights = {document.right}
    for message in Message.objects.filter(document=document):
        if is_visible(membership, user, message):
            rights |= set(message.audience_rights)
    if document.source == "worker":
        from apps.publishing.services import media_reports

        version = media_reports([document]).get(document.id)
        if version:
            rights |= {"reports", version.deliverable.right} | carried_rights(
                user, membership, version.document
            )
    return rights
