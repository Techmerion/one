"""Security notices. Each change to who
opens a business is told to its owner, and a change to a person's own devices or rights to that person: a device
activated, a person added (their link accepted), rights changed, a device locked («Κλείδωμα»), a person removed. (A
locked device opened again, `device_restored`, was the per-business lock's: it stays only to read older records.) One
notice per person per change, the owner's own changes included, through the usual channels and each person's choices
(services.notify). The words are fixed (NOTICE-01): what, when, by whom, the person by role, never by email or by
device name (whoever held a link typed that name), never a link; they lead only to the app's own pages: «Άνθρωποι &
συσκευές» for the owner, whose «Πρόσφατες αλλαγές» name the person (lines()), the person's notices for anyone else. The
office is not told: its agent reads how many changes each client had in the last 7 days (core/office_api.py), its
«Αποστολές» show who and what to administrators only, and the client's audit trail holds each change in the record that
made it, marked `security` with its kind and the person it is about.

The office giving a member of its staff or its assistant access to a business, changing what they see there or
taking it away, is told to the owner too, in words that say the office
did it, of "one of its members", never who. The rest of the office's own staff matters are told to nobody and not
counted: their devices (one new laptop of a member of staff would reach every client they handle), the office's own
locks of them (Office, Staff, «Κλείδωμα», recorded in the firm's log), and deactivating or reinstating a member of
staff, which the firm records once, not at each client. A client's owner cannot lock an office device
(accounts.revoke_device)."""

from datetime import timedelta
from django.utils import timezone
from core.policy import OFFICE
from core.tenancy import current_scope
from core.validation import deep_link

# The office's own staff, the assistant among them, given the business, what they see there changed, taken from it.
OFFICE_CHANGES = ("office_access_given", "office_rights_changed", "office_access_removed")
CHANGES = (
    "person_added",
    "device_activated",
    "device_replaced",
    "device_restored",
    "rights_changed",
    "device_locked",
    "person_removed",
    *OFFICE_CHANGES,
)
ACTIVATIONS = {
    "person_added",
    "device_activated",
    "device_replaced",
    "device_restored",
}  # the person's own link
RECENT = timedelta(days=7)  # the changes the office's API counts per client
SHOWN = timedelta(
    days=30
)  # «Πρόσφατες αλλαγές»: the relay's memory, so a notice read late still finds its line

# To the person the change is about, the owner included when it is theirs.
YOURS = {
    "person_added": "Η πρόσβασή σας στην επιχείρηση ενεργοποιήθηκε στις {when}.",
    "device_activated": "Ενεργοποιήθηκε νέα συσκευή σας στις {when}.",
    "device_replaced": "Ενεργοποιήθηκε νέα συσκευή σας στις {when}, στη θέση χαμένης συσκευής· οι προηγούμενες "
    "συσκευές σας κλειδώθηκαν.",
    "device_restored": "Μια συσκευή σας που είχε κλειδωθεί ανοίγει ξανά την επιχείρηση, από τις {when}.",
    "rights_changed": "Άλλαξε τι βλέπετε στην επιχείρηση, στις {when}.",
    "device_locked": "Κλειδώθηκε μια συσκευή σας στις {when}· δεν ανοίγει πια την επιχείρηση.",
}
# To the owner, about someone else: by role, never by name.
THEIRS = {
    "person_added": "Νέο πρόσωπο στην επιχείρησή σας ({role}) ενεργοποίησε την πρόσβασή του στις {when}.",
    "device_activated": "Ενεργοποιήθηκε νέα συσκευή {of} στις {when}.",
    "device_replaced": "Ενεργοποιήθηκε νέα συσκευή {of} στις {when}, στη θέση χαμένης συσκευής· οι προηγούμενες "
    "συσκευές του κλειδώθηκαν.",
    "device_restored": "Μια συσκευή {of} που είχε κλειδωθεί ανοίγει ξανά την επιχείρηση, από τις {when}, με νέο "
    "σύνδεσμο.",
    "rights_changed": "Άλλαξε τι βλέπει {one}, στις {when}.",
    "device_locked": "Κλειδώθηκε συσκευή {of} στις {when}· δεν ανοίγει πια την επιχείρηση.",
    "person_removed": "Τέλος πρόσβασης για {one}, στις {when}.",
}
# To the owner, about the office's own staff: the words say the office did it, never who.
BY_OFFICE = {
    "office_access_given": "Το γραφείο έδωσε πρόσβαση στην επιχείρησή σας σε ένα μέλος του, στις {when}.",
    "office_rights_changed": "Το γραφείο άλλαξε τι βλέπει ένα μέλος του στην επιχείρησή σας, στις {when}.",
    "office_access_removed": "Το γραφείο αφαίρεσε την πρόσβαση ενός μέλους του στην επιχείρησή σας, στις {when}.",
}
ELSEWHERE = (
    "Η αλλαγή έγινε σε άλλη επιχείρηση του προσώπου και ισχύει και εδώ."  # a device is its person's key
)
# Locks nobody made (accounts.recorded_elsewhere): five wrong PINs in a row, or the end of passkeys.
PIN_LOCK = "Κλειδώθηκε αυτόματα, μετά από 5 λάθος PIN στη συσκευή."
PASSKEYS_ENDED = (
    "Κλειδώθηκε αυτόματα: το One δεν συνδέεται πια με κλειδί πρόσβασης. Με νέο σύνδεσμο από το γραφείο η συσκευή "
    "ενεργοποιείται ξανά, με PIN."
)
BY_YOU = {
    "office": "Την αλλαγή την έκανε το γραφείο.",
    "owner": "Την αλλαγή την έκανε ο ιδιοκτήτης της επιχείρησης.",
    "elsewhere": ELSEWHERE,
    "pin": PIN_LOCK,
    "passkeys_ended": PASSKEYS_ENDED,
}
BY_THEM = {
    "self": "Την αλλαγή την έκανε το ίδιο το πρόσωπο.",
    "office": "Την αλλαγή την έκανε το γραφείο.",
    "owner": "Την αλλαγή την κάνατε εσείς.",
    "elsewhere": ELSEWHERE,
    "pin": PIN_LOCK,
    "passkeys_ended": PASSKEYS_ENDED,
}
NOT_YOU = "Αν δεν το κάνατε εσείς, καλέστε αμέσως το γραφείο."
UNEXPECTED = "Αν δεν το περιμένατε, καλέστε το γραφείο."
SEE = "Δείτε ποιο πρόσωπο στα «Άνθρωποι & συσκευές», στις «Πρόσφατες αλλαγές»."
# A security notice on the office's «Αποστολές» for anyone who cannot open «Άνθρωποι & συσκευές» (core/views.py).
HIDDEN = "Αλλαγή σε πρόσωπα ή συσκευές· τη βλέπουν ο ιδιοκτήτης και οι διαχειριστές του γραφείου."
# Each change as «Πρόσφατες αλλαγές» names it.
LABELS = {
    "person_added": "Νέο πρόσωπο",
    "device_activated": "Νέα συσκευή",
    "device_replaced": "Νέα συσκευή στη θέση χαμένης",
    "device_restored": "Κλειδωμένη συσκευή ανοίγει ξανά",
    "rights_changed": "Άλλαξε τι βλέπει",
    "device_locked": "Κλείδωμα συσκευής",
    "person_removed": "Τέλος πρόσβασης",
    "office_access_given": "Πρόσβαση μέλους του γραφείου",
    "office_rights_changed": "Άλλαξε τι βλέπει μέλος του γραφείου",
    "office_access_removed": "Τέλος πρόσβασης μέλους του γραφείου",
}


def words(change, by, yours, role, when):
    """The notice's words: `yours` to the person the change is about, else to the owner about the person in `role`."""
    from core.templatetags.labels import ROLE

    if change in BY_OFFICE:
        return " ".join([BY_OFFICE[change].format(when=when), SEE])
    if yours:
        parts = [YOURS[change].format(when=when)]
        # Their own link, or a lock of their own device: only someone else doing it is a warning.
        parts += [NOT_YOU] if change in ACTIVATIONS or by == "self" else [BY_YOU[by], UNEXPECTED]
    else:
        office = role in OFFICE
        parts = [
            THEIRS[change].format(
                when=when,
                role=ROLE.get(role, ""),
                of="προσώπου του γραφείου"
                if office
                else f"προσώπου της επιχείρησής σας ({ROLE.get(role, '')})",
                one="ένα πρόσωπο του γραφείου"
                if office
                else f"ένα πρόσωπο της επιχείρησής σας ({ROLE.get(role, '')})",
            )
        ]
        if change not in ACTIVATIONS:
            parts.append(BY_THEM[by])
        elif change == "device_restored":  # a lock someone chose is undone
            parts.append(UNEXPECTED)
        parts.append(SEE)
    return " ".join(parts)


def _by(actor, subject):
    from apps.businesses.models import Membership

    if (
        actor is None
    ):  # recorded here for a change made at another client of the person (accounts.recorded_elsewhere)
        return "elsewhere"
    if actor.pk == subject.pk:
        return "self"
    return (
        "owner" if Membership.objects.filter(person=actor, role="owner", active=True).exists() else "office"
    )


def recorded(
    event,
    object_id,
    actor,
    change,
    subject,
    metadata=None,
    actor_kind="person",
    told=True,
    at=None,
    by=None,
    owners=True,
):
    """record() for a change to who opens this business, inside its tenant context under its lock (the change's own
    transaction: no change without its notices, no notice without its change). `change`: one of CHANGES, or None when
    nothing changed; `subject`: the person it is about. `told=False` where that person was told at the client where
    the change was made (a device of theirs locked or replaced everywhere). `at`: when the change happened, where it is
    recorded later (a lock finished at the other clients after a restart); the notice and «Πρόσφατες αλλαγές» say that
    time. `by`: who did it, where no person did ("office": the office's link stopped a key a client's owner made).
    `owners=False`: the person only, for a change that never touched this business (that key never opened it)."""
    from apps.audit.services import record
    from apps.businesses.models import Membership

    member = Membership.objects.filter(person=subject).first() if change in CHANGES else None
    office_own = member is not None and member.role in OFFICE and change not in OFFICE_CHANGES
    by = by or _by(actor, subject)
    if member is None or office_own and by != "owner":
        return record(event, object_id, actor, metadata, actor_kind)
    entry = record(
        event,
        object_id,
        actor,
        {
            **(metadata or {}),
            "security": change,
            "person": str(subject.pk),
            **({"at": at.isoformat()} if at else {}),
            **({"by": by} if by in ("office", "pin", "passkeys_ended") and actor is None else {}),
        },
        actor_kind,
    )
    _tell(entry, change, member, by, told, owners)
    return entry


def happened(entry):
    """When a recorded change happened: the record's own time, or the time it carried when recorded later."""
    from datetime import datetime

    return datetime.fromisoformat(entry.metadata["at"]) if entry.metadata.get("at") else entry.created_at


def _tell(entry, change, member, by, told, owners=True):
    """The owner with the right to see «Άνθρωποι & συσκευές», and the person concerned while still a member here, each
    once (the event key names the change). Never the office."""
    from apps.businesses.models import Membership
    from .services import notify

    business = current_scope().business_id
    when = timezone.localtime(happened(entry)).strftime("%d/%m/%Y %H:%M")
    people = deep_link(business, "people/")
    receivers = {}
    for owner in (
        Membership.objects.filter(active=True, role="owner", person__is_active=True).select_related("person")
        if owners
        else ()
    ):
        yours = owner.person_id == member.person_id
        if "people" in owner.rights and (told or not yours):
            receivers[owner.person_id] = (owner.person, words(change, by, yours, member.role, when), people)
    if (
        told
        and member.active
        and member.role not in OFFICE
        and member.person.is_active
        and member.person_id not in receivers
        and change in YOURS
    ):
        receivers[member.person_id] = (
            member.person,
            words(change, by, True, member.role, when),
            deep_link(business, "notifications/"),
        )
    for person, text, path in receivers.values():
        notify(person, f"security:{entry.id}", text, path)


def _changes(since):
    """The client's security changes that happened after `since`, each with `when` it happened (happened()): a change
    recorded later is counted, kept and ordered by its own time. A record is
    never older than its change, so its own time bounds the search first (the records' small index)."""
    from django.db.models import DateTimeField
    from django.db.models.fields.json import KeyTextTransform
    from django.db.models.functions import Cast, Coalesce
    from apps.audit.models import AuditEvent

    return (
        AuditEvent.objects.filter(metadata__has_key="security", created_at__gt=since)
        .annotate(when=Coalesce(Cast(KeyTextTransform("at", "metadata"), DateTimeField()), "created_at"))
        .filter(when__gt=since)
    )


def recent(now=None):
    """Inside a client's tenant context: its security changes in the last 7 days (the audit records marked
    `security`, through their own small index)."""
    now = now or timezone.now()
    return _changes(now - RECENT).count()


# Every change of the 30 days a notice promises; this many only bounds a page that a script gone wrong could fill.
MOST_SHOWN = 500


def lines(limit=MOST_SHOWN, now=None):
    """«Πρόσφατες αλλαγές» on «Άνθρωποι & συσκευές» (owners and office administrators, who see the emails there),
    newest first: when, what, whom and by whom; the line a notice sends its reader to. The records and index of
    recent()."""
    from apps.businesses.models import Membership

    now = now or timezone.now()
    events = list(_changes(now - SHOWN).select_related("actor").order_by("-when", "-sequence")[:limit])
    members = {str(m.person_id): m for m in Membership.objects.select_related("person")}
    result = []
    from apps.businesses.assistant import ASSISTANT_NAME

    for event in events:
        subject, actor = members.get(event.metadata.get("person")), event.actor
        if (
            actor is None and event.metadata.get("by") == "office"
        ):  # the office's link (accounts._office_takes_over)
            by = "Αυτόματα, με σύνδεσμο του γραφείου"
        elif actor is None and event.metadata.get("by") == "pin":  # accounts.sign_in
            by = "Αυτόματα, μετά από 5 λάθος PIN"
        elif actor is None and event.metadata.get("by") == "passkeys_ended":  # accounts migration 0021
            by = "Αυτόματα, με το τέλος των κλειδιών πρόσβασης"
        elif actor is None:  # made at another client of the person (accounts.recorded_elsewhere)
            by = "Αυτόματα, από αλλαγή σε άλλη επιχείρηση"
        elif subject and actor.pk == subject.person_id:
            by = "Από το ίδιο το πρόσωπο"
        elif actor.agent:
            by = "Από τον Βοηθό γραφείου"
        else:
            office = getattr(members.get(str(actor.pk)), "role", "") in OFFICE
            by = ("Από το γραφείο · " if office else "Από ") + actor.email
        # The person as the page's «Άνθρωποι» names them: the assistant by its name, never its technical address.
        whom = (ASSISTANT_NAME if subject.person.agent else subject.person.email) if subject else ""
        result.append(
            {
                "at": happened(event),
                "what": LABELS.get(event.metadata["security"], ""),
                "by": by,
                "whom": whom,
                "role": subject.role if subject else "",
            }
        )
    return result
