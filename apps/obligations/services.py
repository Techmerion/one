import re
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo
from django.utils import timezone
from core.policy import membership_for, OFFICE
from core.state import obligation_action
from core.errors import DomainError
from core.runtime import decrypt_text, encrypt_text
from core.validation import deep_link, text
from apps.audit.services import record
from apps.notifications.models import Notification
from apps.notifications.services import notify_owners, notify_office

# What an email or push notice says about an obligation. The office's own wording (an amount, an IBAN, an
# employee's name) stays behind sign-in, like every other notice.
OBLIGATION_NOTICE = (
    "Έχετε μια εκκρεμότητα στον χώρο σας. Δείτε τι χρειάζεται."  # no "open the link": emails carry none
)
PAYMENT_NOTICE = "Έχετε μια νέα πληρωμή στον χώρο σας. Το ποσό και ο κωδικός πληρωμής είναι εκεί."
REOPENED_NOTICE = "Το γραφείο χρειάζεται ακόμη κάτι για μια εκκρεμότητά σας. Δείτε τι λείπει."
# A payment the client said was made. The office asks for its evidence and «Πλήρωσα»
# stands ("proof"), or it asks for the payment itself again, a separate act that says why ("reopen").
PROOF_NOTICE = "Το γραφείο ζητά αποδεικτικό για μια πληρωμή που δηλώσατε. Δείτε τι χρειάζεται."
STILL_DUE_NOTICE = "Μια πληρωμή σας εκκρεμεί ακόμη. Δείτε τι σημειώνει το γραφείο."
# How the office's note begins under the instructions, by what it asked.
STILL_NEEDED, STILL_DUE, PROOF_ASKED = (
    "Χρειάζονται ακόμη",
    "Η πληρωμή εκκρεμεί ακόμη",
    "Ζητήθηκε αποδεικτικό πληρωμής",
)
CANCELLED = "Ακυρώθηκε"
CANCELLED_NOTICE = "Το γραφείο ακύρωσε μια εκκρεμότητά σας. Δείτε γιατί."
DONE = {"complete", "cancelled"}  # nobody's move any more
from .models import Obligation  # noqa: E402 (kept below the constants, as it always was)


def instructions(item):
    return decrypt_text(item.action_text_enc, "obligation", item.business_id, item.id)


# What a payment is for, as the client reads it, and who is paid. ΦΜΥ and
# ΕΦΚΑ tell the payroll: only people with the payroll right see those.
PAYMENTS = {
    "vat": ("ΦΠΑ", "ΑΑΔΕ"),
    "fmy": ("ΦΜΥ", "ΑΑΔΕ"),
    "efka": ("Εισφορές ΕΦΚΑ", "e-ΕΦΚΑ"),
    "income_tax": ("Φόρος εισοδήματος", "ΑΑΔΕ"),
    "enfia": ("ΕΝΦΙΑ", "ΑΑΔΕ"),
    "other": ("Άλλη πληρωμή", ""),
}
PAYROLL_PAYMENTS = {"fmy", "efka"}
PAYMENT_TEXT = "Πληρώστε το ποσό με τον κωδικό πληρωμής έως την ημερομηνία λήξης και πατήστε «Πλήρωσα»."


def rights_of(item):
    """The rights that open a deadline: tasks, and payroll too for one that tells the payroll."""
    return {"tasks", "payroll"} if item.right == "payroll" else {"tasks"}


def visible(rights, items=None):
    """The deadlines a person with these rights sees."""
    items = Obligation.objects.all() if items is None else items
    if "tasks" not in rights:
        return items.none()
    return items if "payroll" in rights else items.exclude(right="payroll")


def payment(item):
    """A payment's words, amount and code, or None for a deadline that asks something else."""
    import json

    if not item.category:
        return None
    data = json.loads(decrypt_text(item.payment_enc, "obligation-payment", item.business_id, item.id) or "{}")
    name, payee = PAYMENTS.get(item.category, ("Πληρωμή", ""))
    return {
        "category": item.category,
        "name": name,
        "payee": payee,
        "amount": data.get("amount", ""),
        "code": data.get("code", ""),
    }


def set_payment(item, category, amount, code):
    """Before the deadline is saved: what it pays, the amount in euro (1.234,56 or 1234.56) and the RF code."""
    import json
    from core.validation import euro_amount, payment_code

    if category not in PAYMENTS:
        raise DomainError("invalid_payment_category")
    item.category = category
    item.right = "payroll" if category in PAYROLL_PAYMENTS else "tasks"
    amount = euro_amount(amount)
    if not amount:
        raise DomainError("invalid_amount", "Το ποσό της πληρωμής πρέπει να είναι πάνω από μηδέν.")
    value = {"amount": str(amount), "code": payment_code(code)}
    item.payment_enc = encrypt_text(json.dumps(value), "obligation-payment", item.business_id, item.id)


def set_instructions(item, value):
    item.action_text_enc = encrypt_text(value, "obligation", item.business_id, item.id)


# One such note, up to the next one of the office's or the end.
_STILL_DUE_NOTE = re.compile(
    rf"\n{STILL_DUE} \(\d\d/\d\d\): .*?(?=\n(?:{STILL_DUE}|{PROOF_ASKED}|{CANCELLED}) \(|\Z)", re.S
)


def words_for(item, office, words=None):
    """A deadline's words as its reader meets them: whole for the office. For the client of a payment that is not asked
    for any more (said paid, verified, cancelled, or only its evidence is wanted), without the standard sentence that
    asks for the money and without why it was asked for again («Η πληρωμή εκκρεμεί ακόμη»): they stayed on the
    payment's page and in the calendar file, naming a code the page no longer shows and a button that is not there.
    What else the office wrote stays, and its request for the evidence with it."""
    words = instructions(item) if words is None else words
    if office or not item.category or (item.status == "open" and not item.proof_sent_at):
        return words
    return _STILL_DUE_NOTE.sub("", "\n" + words.removeprefix(PAYMENT_TEXT)).lstrip("\n")


DECLARED_PAID = "Δηλώσατε ότι πληρώσατε. Δεν χρειάζεται να πληρώσετε ξανά."


def payment_note(item, words=None):
    """What the office last wrote when it sent a payment back to the client, for the calendar's card: the evidence it
    needs while that is what is asked ("proof"), or why the payment is still to be made once it asked for that again.
    Empty for every other deadline and state: those show their instructions whole."""
    lead = {"proof": PROOF_ASKED, "open": STILL_DUE}.get(item.status) if item.category else None
    if not lead:
        return ""
    words = instructions(item) if words is None else words
    start = words.rfind(f"\n{lead} (")
    return words[start + 1 :] if start >= 0 else ""


# The years a deadline may fall in: anything else is a slip, and a year such as 1 or 9999 broke the reminders' dates.
FIRST_YEAR, LAST_YEAR = 2000, 2100
YEARS_TEXT = f"Η ημερομηνία πρέπει να είναι από το {FIRST_YEAR} έως το {LAST_YEAR}."
PAST_TEXT = "Η προθεσμία έχει ήδη περάσει. Ελέγξτε την ημερομηνία."


def due_from(data):
    """A deadline as the office gives it: a day (the end of that day, Greek time, as tax deadlines run) from the form,
    or an exact moment with its time zone from an import."""
    from django.utils.dateparse import parse_date, parse_datetime

    if data.get("due_date"):
        try:
            day = parse_date(text(data["due_date"], 10, "invalid_due_date"))
        except ValueError:  # written as a date, but no such day (2026-02-30)
            day = None
        if not day:
            raise DomainError("invalid_due_date", "Η ημερομηνία δεν διαβάζεται.")
        if not FIRST_YEAR <= day.year <= LAST_YEAR:
            raise DomainError("invalid_due_date", YEARS_TEXT)
        return timezone.make_aware(datetime.combine(day, time(23, 59)))
    try:
        due = parse_datetime(text(data.get("due_at", ""), 40, "timezone_required"))
    except ValueError:
        raise DomainError("invalid_due_date", "Η ημερομηνία δεν διαβάζεται.")
    if not due or timezone.is_naive(due):
        raise DomainError("timezone_required")
    if not FIRST_YEAR <= due.year <= LAST_YEAR:
        raise DomainError("invalid_due_date", YEARS_TEXT)
    return due


def refuse_past(due):
    """Where the office enters a deadline (its form, «Αποστολή σε πελάτες», its API), one whose moment has passed is
    refused. A day ends at 23:59 Greek time, so today's is still taken."""
    if due <= timezone.now():
        raise DomainError("due_in_past", PAST_TEXT)


KEY_REUSED = (
    "Αυτό το κλειδί (key) ονομάζει ήδη άλλη προθεσμία ή πληρωμή του πελάτη. "
    "Δώστε σε κάθε προθεσμία ή πληρωμή το δικό της κλειδί."
)


def _action_hash(obligation_id, action_text):
    """Keyed digest of the original instructions, stored in the creation audit event so retries compare against
    what was originally requested even after a reopening or cancellation appends a note, with no plaintext in audit."""
    from django.conf import settings
    from core.crypto import token_digest

    return token_digest(settings.TOKEN_PEPPER, action_text, f"obligation-action:{obligation_id}")


def same_request(prior, data):
    """Whether `data` asks again for the deadline or payment `prior` (the same key sent again), or names another one
    with its key: another day, title, kind, instructions, reminders, amount or code. A second payment under the first
    one's key was answered with the first, and later changed instructions or reminders were still accepted
    as a replay. Compares against the creation audit digest when present so legitimate retries
    after a reopening or cancellation note still succeed."""
    import secrets
    from apps.audit.models import AuditEvent
    from core.validation import euro_amount, payment_code

    category = str(data.get("category") or "")
    title = data.get("title") or (PAYMENTS[category][0] if category in PAYMENTS else "")
    action = data.get("action_text") or (PAYMENT_TEXT if category else "")
    if (
        prior.category != category
        or prior.title != text(title, 180)
        or prior.due_at != due_from(data)
        or not action
    ):
        return False
    action_clean = text(action, 1000)
    created = (
        AuditEvent.objects.filter(event="obligation.created", object_id=str(prior.id))
        .only("metadata")
        .first()
    )
    meta = created.metadata if created and isinstance(created.metadata, dict) else {}
    saved_hash = meta.get("action_hash")
    if isinstance(saved_hash, str) and saved_hash:
        if not secrets.compare_digest(saved_hash, _action_hash(prior.id, action_clean)):
            return False
    else:
        stored = instructions(prior)
        if stored != action_clean and not (
            prior.revision > 1
            and stored.startswith(
                tuple(
                    f"{action_clean}\n{lead} (" for lead in (STILL_NEEDED, STILL_DUE, PROOF_ASKED, CANCELLED)
                )
            )
        ):
            return False
    given = data.get("reminders")
    if given is not None and given != "":
        if list(prior.reminder_days) != reminder_days(given):
            return False
    elif meta.get("explicit_reminders") is True:
        return False
    if not category:
        return True
    paid = payment(prior)
    return paid["amount"] == str(euro_amount(data.get("amount"))) and paid["code"] == payment_code(
        data.get("code")
    )


def create_obligation(data, actor=None, rights=None, key="", credential=None, future_only=False):
    """A deadline for the client, or a payment with its amount and code, from the office's form,
    its composer or its own script (`key`: a script's name for it, so a retry returns the first one). `rights`: those
    of the person adding it, among which a ΦΜΥ or ΕΦΚΑ payment needs the payroll right. The client's people hear of it
    at once; the reminders follow reminder_stages(), on the days `reminders` names or the office's own. `future_only`:
    entered by the office, so a past deadline is refused (refuse_past). Returns the deadline and whether it is new."""
    from core.tenancy import current_scope

    key = text(key or "", 80, "invalid_key").strip()
    if key:
        prior = Obligation.objects.filter(external_key=key).first()
        if prior:
            if not same_request(prior, data):
                raise DomainError("key_reused", KEY_REUSED, 409)
            return prior, False
    due = due_from(data)
    category = str(data.get("category") or "")
    if future_only:
        refuse_past(due)
    if category and category not in PAYMENTS:
        raise DomainError("invalid_payment_category")
    if not category and (data.get("amount") or data.get("code")):
        # A payment sent without its category was saved as a plain deadline, its amount and code dropped, and the
        # sender read "done".
        raise DomainError(
            "payment_category_required",
            "Ένα ποσό ή ένας κωδικός πληρωμής χρειάζεται και το είδος της πληρωμής (category).",
        )
    title = data.get("title") or (PAYMENTS[category][0] if category else "")
    action = data.get("action_text") or (PAYMENT_TEXT if category else "")
    if not title or not action:
        raise DomainError("action_text_required")
    given = data.get("reminders")
    days = office_reminders() if given is None or given == "" else reminder_days(given)
    now = timezone.now()
    item = Obligation(
        title=text(title, 180),
        due_at=due,
        external_key=key,
        reminder_days=days,
        next_reminder_at=next_reminder(due, now + QUIET_AFTER_NOTICE, days),
    )
    item.business_id = current_scope().business_id
    action_clean = text(action, 1000)
    set_instructions(item, action_clean)
    if category:
        set_payment(item, category, data.get("amount"), data.get("code"))
        if rights is not None and not rights_of(item) <= set(rights):
            raise DomainError(
                "payroll_right_required",
                "Οι πληρωμές ΦΜΥ και ΕΦΚΑ αφορούν τη μισθοδοσία: τις προσθέτει "
                "όποιος έχει το δικαίωμα μισθοδοσίας.",
                403,
            )
    item.save()
    notify_owners(
        f"obligation-created:{item.id}",
        PAYMENT_NOTICE if category else OBLIGATION_NOTICE,
        deep_link(item.business_id, f"obligations/{item.id}/"),
        *sorted(rights_of(item)),
        obligation=item,
    )
    record(
        "obligation.created",
        item.id,
        actor,
        {
            **({"category": category} if category else {}),
            **({"key": key} if key else {}),
            **({"credential": str(credential.id)} if credential else {}),
            **({"action_hash": _action_hash(item.id, action_clean)} if key else {}),
            **({"explicit_reminders": given is not None and given != ""} if key else {}),
        },
        actor_kind="person" if actor else "service",
    )
    return item, True


# When the client hears of a deadline again: on the days before it the office set, its own default in «Ρυθμίσεις
# γραφείου» or the deadline's own, at nine in the morning Greek time, on the working day before when that day is not
# one; never daily. Nothing on its day unless the office asks for it (0), and nothing after it: a deadline that lapses
# undone is the office's to chase, by phone or Viber, and the office hears of it at once (tell_office_lapsed).
# A moment within QUIET_AFTER_NOTICE of the notice that announced it, or of a reopening, is skipped.
QUIET_AFTER_NOTICE = timedelta(hours=12)
MAX_REMINDERS = 8
MAX_REMINDER_DAYS = 90
REMINDERS_HELP = (
    "Γράψτε τις ημέρες πριν από τη λήξη, χωρισμένες με κόμμα, π.χ. «14, 7, 2»: έως 8 υπενθυμίσεις, "
    "από 0 (την ημέρα της λήξης) έως 90 ημέρες πριν."
)
LAPSED_NOTICE = "Μια προθεσμία πελάτη έληξε χωρίς να γίνει. Δείτε ποια και επικοινωνήστε με τον πελάτη."


def reminder_days(value):
    """The days before a deadline when the client is reminded, as the office writes them («14, 7, 2») or its systems
    send them ([14, 7, 2]): whole days from 0 (its own day) to 90, at most 8, earliest first; [] for none."""
    import re

    if isinstance(value, str):
        value = [part for part in value.replace(";", ",").split(",") if part.strip()]
    if not isinstance(value, (list, tuple)) or len(value) > 2 * MAX_REMINDERS:
        raise DomainError("invalid_reminders", REMINDERS_HELP)
    days = set()
    for part in value:
        if (
            isinstance(part, bool)
            or not isinstance(part, (int, str))
            or not re.fullmatch(r"[0-9]{1,3}", str(part).strip())
        ):
            raise DomainError("invalid_reminders", REMINDERS_HELP)
        days.add(int(str(part).strip()))
    if len(days) > MAX_REMINDERS or any(day > MAX_REMINDER_DAYS for day in days):
        raise DomainError("invalid_reminders", REMINDERS_HELP)
    return sorted(days, reverse=True)


def office_reminders():
    """Inside a client's space: the reminders its office gives a new deadline (Firm.reminder_days)."""
    from apps.businesses.models import Business, Firm, default_reminders
    from core.tenancy import current_scope

    firm = Business.objects.filter(id=current_scope().business_id).values_list("firm_id", flat=True).first()
    days = Firm.objects.filter(id=firm).values_list("reminder_days", flat=True).first()
    return list(days) if isinstance(days, list) else default_reminders()


def reminder_stages(due_at, days=None):
    """The moments a deadline is reminded, in order: nine in the morning Greek time, `days` days before it (on the
    working day before, when that is not one), and never later than an hour before it."""
    from apps.businesses.models import default_reminders
    from .greek_holidays import public_holidays

    days = default_reminders() if days is None else days
    athens = ZoneInfo("Europe/Athens")
    due = due_at.astimezone(athens)
    off = public_holidays([due.year - 1, due.year])

    def working(day):
        return day.weekday() < 5 and day not in off

    moments = set()
    for count in days:
        day = due.date() - timedelta(days=count)
        while not working(day):
            day -= timedelta(days=1)
        moments.add(min(datetime.combine(day, time(9), athens), due - timedelta(hours=1)))
    return sorted(moments)


def next_reminder(due_at, after, days=None):
    """The first reminder after `after`, or None once the last one went."""
    return next((moment for moment in reminder_stages(due_at, days) if moment > after), None)


def reminder_notice(item, now):
    """What a reminder says, by how far the deadline is: (stage, words), the stage naming the days left so that each
    reminder is its own notice. Never the office's own words."""
    athens = ZoneInfo("Europe/Athens")
    left = max(0, (item.due_at.astimezone(athens).date() - now.astimezone(athens).date()).days)
    what = "μια πληρωμή σας" if item.category else "μια προθεσμία σας"
    see = "Το ποσό και ο κωδικός πληρωμής είναι στον χώρο σας." if item.category else "Δείτε τι χρειάζεται."
    if left == 0:
        return "d0", f"Σήμερα λήγει {what}. {see}"
    return f"d{left}", f"{'Αύριο' if left == 1 else f'Σε {left} ημέρες'} λήγει {what}. {see}"


def tell_office_lapsed(item):
    """A deadline that lapsed undone, to the office members who may open it. Once per revision: its alert is."""
    needed = rights_of(item)
    notify_office(
        f"obligation:{item.id}:r{item.revision}:lapsed",
        LAPSED_NOTICE,
        deep_link(item.business_id, f"obligations/{item.id}/"),
        lambda member: needed <= set(member.rights),
        obligation=item,
    )  # answered while it waited (quiet hours): not sent (should_cancel)


def act(user, obligation_id, action, note="", revision=None):
    member = membership_for(user, "tasks")
    note = text(note, 1000, "note_too_long")
    item = visible(member.rights, Obligation.objects.select_for_update()).filter(id=obligation_id).first()
    if not item:
        from django.http import Http404

        raise Http404
    if str(revision) != str(
        item.revision
    ):  # acted on the page of an older revision: what it asks has changed
        raise DomainError("obligation_changed", "Η εκκρεμότητα άλλαξε. Ανανεώστε τη σελίδα.", 409)
    if action in {"complete", "reopen", "cancel", "proof"} and member.role not in OFFICE:
        raise DomainError("office_required", status=403)
    if action in {"complete", "reopen", "cancel", "proof"} and not note.strip():
        raise DomainError("verification_note_required")
    if (
        action == "proof" and not item.category
    ):  # only a payment is said paid: another deadline is opened again
        raise DomainError("invalid_obligation_action", status=409)
    if action == "submit" and item.status == "received":
        return item  # «Πλήρωσα» pressed again: already said, so no new time, audit event or notice
    evidence = action == "submit" and item.status == "proof"  # «Έστειλα το αποδεικτικό», no second «Πλήρωσα»
    item.status = obligation_action(item.status, action, member.role in OFFICE)
    now = timezone.now()
    if action == "acknowledge":
        item.acknowledged_at = now
    if action == "submit" and not evidence:  # the payment keeps the time it was said made
        item.submitted_at = now
    if evidence:
        item.proof_sent_at = now  # from here its page asks for no money, until the office asks to pay again
    if action in {"reopen", "proof"}:
        item.proof_sent_at = None  # asked to pay again, or for the evidence once more
    if action == "complete":
        item.verified_at = now
        item.verified_by = user
        item.verification_note_enc = encrypt_text(note, "obligation-note", item.business_id, item.id)
    if action == "reopen":  # the client hears of it now, below, and is reminded as of a new deadline
        item.revision += 1
        item.next_reminder_at = next_reminder(item.due_at, now + QUIET_AFTER_NOTICE, item.reminder_days)
        item.verified_at = None
        item.verified_by = None
        # What is still needed is what the client reads next, under the instructions. Of
        # a payment it is why it is asked for again, which the calendar's card says too.
        lead = STILL_DUE if item.category else STILL_NEEDED
        set_instructions(
            item, f"{instructions(item)}\n{lead} ({timezone.localtime(now):%d/%m}): {note.strip()}"
        )
    if action == "proof":  # a page from before is refused (revision); what evidence, under the instructions
        item.revision += 1
        set_instructions(
            item, f"{instructions(item)}\n{PROOF_ASKED} ({timezone.localtime(now):%d/%m}): {note.strip()}"
        )
    if (
        action == "cancel"
    ):  # a page or a «Πλήρωσα» from before is refused (revision); why, under the instructions
        item.revision += 1
        set_instructions(
            item, f"{instructions(item)}\n{CANCELLED} ({timezone.localtime(now):%d/%m}): {note.strip()}"
        )
    item.save()
    if item.status in DONE or action in {"reopen", "proof"}:
        Notification.objects.filter(
            obligation=item, status__in=["queued", "failed", "blocked", "undelivered"]
        ).update(status="cancelled")
    if action in {"reopen", "cancel", "proof"}:
        # The request for evidence is no deadline's notice: it also goes after the payment's date, when the office
        # usually looks (notifications.valid_until). One to pay again follows the deadlines' rule, as before.
        event, words = {
            "reopen": ("reopened", STILL_DUE_NOTICE if item.category else REOPENED_NOTICE),
            "cancel": (item.status, CANCELLED_NOTICE),
            "proof": ("proof", PROOF_NOTICE),
        }[action]
        notify_owners(
            f"obligation:{item.id}:r{item.revision}:{event}",
            words,
            deep_link(item.business_id, f"obligations/{item.id}/"),
            *sorted(rights_of(item)),
            obligation=item,
        )
    record("obligation." + ("evidence" if evidence else action), item.id, user, {"revision": item.revision})
    if member.role not in OFFICE:
        needed = rights_of(item)
        notify_office(
            f"obligation:{item.id}:{action}:{item.revision}",
            "Ελέγξτε τη νέα ενέργεια του πελάτη στην εκκρεμότητα.",
            deep_link(item.business_id, f"obligations/{item.id}/"),
            lambda member: needed <= set(member.rights),
        )
    return item


def reminders():
    now = timezone.now()
    scheduled = 0
    for item in Obligation.objects.select_for_update().filter(status="open", next_reminder_at__lte=now):
        # Said as things stand now, once per reminder: a sweep that ran late never sends a stale "in seven days". Never
        # once the deadline has passed: the office hears of that instead (tell_office_lapsed).
        if now < item.due_at:
            stage, words = reminder_notice(item, now)
            # Late from an earlier day (the server was down on it), it still goes, saying how far the deadline is, but
            # never as one on the deadline's own day, unless the office chose that day (0).
            if stage != "d0" or 0 in item.reminder_days:
                scheduled += bool(
                    notify_owners(
                        f"obligation:{item.id}:r{item.revision}:{stage}",
                        words,
                        deep_link(item.business_id, f"obligations/{item.id}/"),
                        *sorted(rights_of(item)),
                        obligation=item,
                    )
                )
        item.next_reminder_at = next_reminder(item.due_at, now, item.reminder_days)
        item.save(update_fields=["next_reminder_at"])
    from .document_requests import reminders as asked

    scheduled += asked(
        now
    )  # documents the office asked for, on the same days and rules (document_requests.py)
    from apps.approvals.models import Approval
    from apps.approvals.services import cancel_unreachable, retire_stale
    from apps.decisions.models import Decision
    from apps.notifications.services import notify

    cancel_unreachable("no_access")  # an approval its approver can no longer open is settled, not reminded
    retire_stale()  # nor is one that waits on a report version another has replaced
    for approval in Approval.objects.select_for_update().filter(
        decision="pending", next_reminder_at__lte=now
    ):
        key = f"approval:{approval.id}:v{approval.version}:{now.date().isoformat()}"
        scheduled += bool(
            notify(
                approval.approver,
                key,
                "Εξετάστε το αίτημα και επιλέξτε έγκριση ή απόρριψη.",
                deep_link(approval.business_id, "business/#approvals"),
            )
        )
        approval.next_reminder_at = next_working_reminder(now + timedelta(days=1))
        approval.save(update_fields=["next_reminder_at"])
    # Daily idempotent reminders, on working days as the others, keyed by the Athens date the proposal's own
    # notice also uses; a confirmed decision is rechecked again immediately before sending.
    today = timezone.localdate(now)
    for decision in (
        Decision.objects.filter(confirmed_at__isnull=True)
        if next_working_reminder(now).date() == today
        else ()
    ):
        key = f"decision:{decision.id}:v{decision.version}:{today.isoformat()}"
        scheduled += bool(
            notify_owners(
                key,
                "Διαβάστε την πρόταση και επιβεβαιώστε αν συμφωνείτε.",
                deep_link(decision.business_id, "business/#decisions"),
                "decisions",
            )
        )
    return scheduled


def next_working_reminder(start):
    from .greek_holidays import public_holidays

    local = start.astimezone(ZoneInfo("Europe/Athens"))
    days = public_holidays([local.year, local.year + 1])
    for _ in range(370):
        if local.weekday() < 5 and local.date() not in days:
            return local.replace(hour=9, minute=0, second=0, microsecond=0)
        local += timedelta(days=1)
    raise DomainError("calendar_configuration_invalid")


def _calendar_words(item, office):
    """A deadline's words in the calendar file. A payment the client said they made says so, and never asks for the
    money: the file is read outside the app, where nothing else would say it."""
    words = words_for(item, office)
    if office or not item.category or item.status not in {"received", "proof"}:
        return words
    return f"{DECLARED_PAID}\n{words}" if words else DECLARED_PAID


def ics_calendar(rights, office=False):
    def escape(text):
        return (
            text.replace("\\", "\\\\")
            .replace(";", "\\;")
            .replace(",", "\\,")
            .replace("\n", "\\n")
            .replace("\r", "")
        )

    rows = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Techmerion One//Action Calendar//EL",
        "CALSCALE:GREGORIAN",
    ]
    for item in visible(rights).exclude(status__in=DONE).order_by("due_at"):
        rows += [
            "BEGIN:VEVENT",
            f"UID:{item.id}@techmerion",
            f"DTSTAMP:{item.updated_at.strftime('%Y%m%dT%H%M%SZ')}",
            f"DTSTART:{item.due_at.strftime('%Y%m%dT%H%M%SZ')}",
            "SUMMARY:" + escape(item.title),
            "DESCRIPTION:" + escape(_calendar_words(item, office)),
            "END:VEVENT",
        ]
    rows += ["END:VCALENDAR"]
    # Fold UTF-8 lines at <=75 octets without cutting a code point (RFC 5545).
    folded = []
    for row in rows:
        current = ""
        for char in row:
            if len((current + char).encode()) > 74:
                folded.append(current)
                current = " " + char
            else:
                current += char
        folded.append(current)
    return ("\r\n".join(folded) + "\r\n").encode()
