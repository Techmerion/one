"""The invitation email: when the office creates a client, invites a person, adds a member of
staff or issues a device link, the person gets an email at once with the activation link and the steps to install
and activate. It is the one email that carries a link, as the safety notice says (templates/_never_ask.html,
channels.EMAIL_FOOTER): the office tells the person to expect it.

Sent while the office waits, after the invitation is committed and with no transaction open, so the office sees at
once whether it went and keeps the link to hand over another way. The link is never stored or audited: the audit
chain and the invitation keep only when it was sent and what the mail server answered."""

from django.conf import settings
from django.utils import timezone
from core.policy import OFFICE
from core.tenancy import tenant_context

MESSAGES = {
    "sent": "Το email με τον σύνδεσμο και τις οδηγίες στάλθηκε στο {address}.",
    "local": "Περιβάλλον ανάπτυξης: το email γράφτηκε στον φάκελο αλληλογραφίας της δοκιμής, δεν στάλθηκε. "
    "Δώστε τον σύνδεσμο με άλλον τρόπο.",
    "failed": "Το email προς {address} δεν στάλθηκε. Δώστε τον σύνδεσμο με άλλον τρόπο, ή εκδώστε νέα πρόσκληση "
    "αργότερα.",
    "unknown": "Δεν είναι βέβαιο ότι το email προς {address} στάλθηκε. Ρωτήστε τον παραλήπτη· αν δεν το έλαβε, δώστε "
    "τον σύνδεσμο με άλλον τρόπο.",
}


def windows_app_available():
    """The Windows app is offered for download once its file is configured (settings.WINDOWS_APP_FILE)."""
    from pathlib import Path

    return bool(settings.WINDOWS_APP_FILE) and Path(settings.WINDOWS_APP_FILE).is_file()


def _intro(invitation, business, firm_name):
    if invitation.role in OFFICE:
        return (
            f"Σας πρόσθεσαν στο προσωπικό του γραφείου «{firm_name}» στο Τεκμήριον One, τον χώρο όπου "
            "συνεργαζόμαστε με τους πελάτες μας."
        )
    if invitation.replaces_devices:
        return (
            f"Αυτός είναι ο σύνδεσμος για τη νέα σας συσκευή στο Τεκμήριον One («{business.name}»). Όταν "
            "ενεργοποιηθεί, οι προηγούμενες συσκευές σας κλειδώνουν."
        )
    if invitation.role == "owner":
        return (
            f"Το γραφείο «{firm_name}» άνοιξε για την επιχείρησή σας «{business.name}» τον ιδιωτικό σας χώρο στο "
            "Τεκμήριον One: εκεί βλέπετε τους αριθμούς σας, τις προθεσμίες και ό,τι πρέπει να κάνετε, τα "
            "αρχεία μας και τα μηνύματά μας."
        )
    return (
        f"Σας προσκάλεσαν στον χώρο της επιχείρησης «{business.name}» στο Τεκμήριον One, όπου συνεργάζεται με το "
        f"γραφείο «{firm_name}»."
    )


def compose(invitation, url, business, firm_name):
    """The subject and the plain text of the email."""
    expires = timezone.localtime(invitation.expires_at).strftime("%d/%m/%Y στις %H:%M")
    lines = [
        "Καλημέρα σας,",
        "",
        _intro(invitation, business, firm_name),
        "",
        "Ο σύνδεσμος ενεργοποίησης:",
        url,
        "",
        f"Λειτουργεί μία φορά και λήγει {expires} (ώρα Ελλάδας). Ενεργοποιεί μία συσκευή: κάθε άτομο έχει "
        "έως δύο συσκευές.",
        "",
    ]
    if windows_app_available():
        lines += [
            "Σε υπολογιστή με Windows",
            "1. Ανοίξτε τον σύνδεσμο στον υπολογιστή.",
            "2. Πατήστε «Λήψη της εφαρμογής για Windows» και ανοίξτε το αρχείο που κατέβηκε. Εγκαθίσταται "
            "μόνο για εσάς, χωρίς κωδικό διαχειριστή.",
            "3. Γυρίστε στη σελίδα του συνδέσμου και πατήστε «Άνοιγμα στην εφαρμογή».",
            "4. Στην εφαρμογή πατήστε «Αποδέχομαι και ενεργοποιώ» και επιλέξτε ένα PIN 6 ψηφίων, δύο φορές.",
        ]
    else:
        lines += [
            "Σε υπολογιστή με Windows",
            "1. Ανοίξτε τον σύνδεσμο στον Edge ή στον Chrome.",
            "2. Πατήστε «Αποδέχομαι και ενεργοποιώ» και επιλέξτε ένα PIN 6 ψηφίων, δύο φορές.",
        ]
    # A Mac uses Safari's web app in the Dock: it gets Safari's cookies, the device key among
    # them, once when it is added, and from then on keeps its own data apart from Safari's.
    lines += [
        "",
        "Σε Mac (macOS 14 ή νεότερο)",
        "1. Ανοίξτε τον σύνδεσμο στο Safari, όχι σε άλλον browser.",
        "2. Πατήστε «Αποδέχομαι και ενεργοποιώ» και επιλέξτε ένα PIN 6 ψηφίων, δύο φορές.",
        "3. Στο Safari επιλέξτε Αρχείο › «Προσθήκη στο Dock». Από εκεί και πέρα το Τεκμήριον One ανοίγει από "
        "το Dock, σε δικό του παράθυρο.",
    ]
    lines += [
        "",
        "Σε κινητό (iPhone ή Android)",
        "1. Ανοίξτε τον σύνδεσμο στο κινητό.",
        "2. Πατήστε «Αποδέχομαι και ενεργοποιώ» και επιλέξτε ένα PIN 6 ψηφίων, δύο φορές.",
        "3. Προσθέστε τη σελίδα στην αρχική οθόνη: στο iPhone Κοινοποίηση › «Προσθήκη στην οθόνη Αφετηρίας», "
        "στο Android μενού › «Προσθήκη στην αρχική οθόνη».",
        "",
        "Από εκεί και πέρα ανοίγετε το Τεκμήριον One από το εικονίδιό του και μπαίνετε με το PIN σας. Για "
        "δεύτερη συσκευή ζητήστε νέο σύνδεσμο από το γραφείο, μέσα από την εφαρμογή.",
        "Αν ξεχάσετε το PIN ή χάσετε τη συσκευή και δεν έχετε άλλη ενεργή, καλέστε το γραφείο στον αριθμό που "
        "ήδη γνωρίζετε: θα σας στείλει νέο σύνδεσμο.",
        "",
        "Για την ασφάλειά σας",
        "- Αυτό είναι το μόνο email με σύνδεσμο που σας στέλνουμε, και σας είπαμε ότι θα έρθει. Αν δεν το "
        "περιμένατε, μην ανοίξετε τον σύνδεσμο και καλέστε το γραφείο.",
        "- Μην το προωθήσετε: όποιος ανοίξει πρώτος τον σύνδεσμο ενεργοποιεί τη δική του συσκευή.",
        "- Το γραφείο δεν σας ζητά ποτέ με email κωδικούς TaxisNet, κωδικούς επιβεβαίωσης ή πληρωμή σε νέο IBAN.",
        "- Το PIN σας δεν το λέτε σε κανέναν, ούτε στο γραφείο: δεν θα σας το ζητήσουμε ποτέ.",
        "",
        firm_name,
    ]
    where = "το γραφείο" if invitation.role in OFFICE else f"«{business.name}»"
    return f"Τεκμήριον One · Ενεργοποίηση για {where}", "\n".join(lines)


def email_invitation(invitation, token, business, actor=None):
    """Send the link to the invited person and record the outcome. Returns what the office is told."""
    from apps.audit.services import lock_audit_chain, record
    from apps.businesses.models import Firm
    from apps.notifications import channels
    from .models import Invitation, Person
    from .services import activation_url

    address = Person.objects.filter(pk=invitation.person_id).values_list("email", flat=True).first()
    firm_name = Firm.objects.filter(id=business.firm_id).values_list("name", flat=True).first() or "Τεκμήριον"
    subject, body = compose(invitation, activation_url(invitation, token), business, firm_name)
    # Recorded before the mail server is reached: a restart after it took the email left «Χωρίς email» on a link that
    # may already be in the inbox. Nothing sends it again by itself.
    with tenant_context(invitation.business_id, actor.pk if actor else None):
        lock_audit_chain()
        Invitation.objects.filter(id=invitation.id).update(emailed_at=timezone.now(), email_status="unknown")
    try:
        result = channels.send_mail(address, subject, body, f"invitation-{invitation.id}")
    except Exception:  # anything escaping the adapter may have happened after the server took it
        result = channels.DeliveryResult("unknown", error_code="provider_exception")
    status = (
        "local"
        if result.error_code == "email_not_configured"
        else result.status
        if result.status in {"sent", "failed", "unknown"}
        else "failed"
    )
    with tenant_context(invitation.business_id, actor.pk if actor else None):
        lock_audit_chain()
        Invitation.objects.filter(id=invitation.id).update(emailed_at=timezone.now(), email_status=status)
        record("invitation.emailed", invitation.id, actor, {"status": status, "error": result.error_code})
    return {"status": status, "to": address, "message": MESSAGES[status].format(address=address)}
