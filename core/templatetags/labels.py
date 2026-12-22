"""Template filters for what people read: Greek words for internal status codes and local times.
Registered as a template builtin (config/settings.py), so templates need no {% load %}."""

import re
import uuid
from datetime import UTC, datetime
from urllib.parse import urlsplit
from django import template
from django.conf import settings
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.html import escape, format_html
from django.utils.safestring import mark_safe

register = template.Library()

STATUS = {
    "ai_failed": "Ο έλεγχος AI σταμάτησε",
    "answered": "Απαντήθηκε",
    "applied": "Εφαρμόστηκε",
    "awaiting_ai": "Αναμονή ελέγχου AI",
    "blocked": "Μπλοκαρίστηκε",
    "cancelled": "Ακυρώθηκε",
    "closed": "Κλειστό",
    "complete": "Ολοκληρώθηκε",
    "consumed": "Χρησιμοποιήθηκε",
    "delivered": "Παραδόθηκε",
    "draft": "Πρόχειρο",
    "exception": "Χρειάζεται έλεγχο",
    "failed": "Απέτυχε",
    "held_rebound": "Σε αναμονή",
    "ignored": "Αγνοήθηκε",
    "leased": "Σε εξέλιξη",
    "media_review": "Έλεγχος πολυμέσων",
    "no_active_device": "Χωρίς ενεργή συσκευή",
    "not_matched": "Δεν ταιριάζει",
    "expired": "Έληξε",
    "ok": "Εντάξει",
    "open": "Ανοιχτό",
    "opened": "Ανοίχτηκε",
    "pending": "Σε αναμονή",
    "processed": "Επεξεργάστηκε",
    "published": "Δημοσιεύτηκε",
    "queued": "Στην ουρά",
    "ready": "Έτοιμο",
    "received": "Παραλήφθηκε",
    "retry": "Νέα προσπάθεια",
    "review": "Προς έλεγχο",
    "sent": "Στάλθηκε",
    "stale": "Ληγμένο",
    "superseded": "Αντικαταστάθηκε",
    "todo": "Προς εκτέλεση",
    "undelivered": "Δεν παραδόθηκε",
    "unknown": "Άγνωστο",
    "unlinked": "Αποσυνδέθηκε",
    "unresolved": "Εκκρεμεί",
    "unsupported": "Δεν υποστηρίζεται",
    "withdrawn": "Αποσύρθηκε",
    "new": "Νέο",
    "running": "Σε εξέλιξη",
    "done": "Ολοκληρώθηκε",
    "approved": "Εγκρίθηκε",
    "rejected": "Απορρίφθηκε",
    "internal": "Εσωτερικό αίτημα",
    "office_prepared": "Από το γραφείο",
    "assigned": "Ανατέθηκε",
    "in_progress": "Σε επεξεργασία",
    "waiting_client": "Αναμονή πελάτη",
}
CHANNEL = {
    "app": "εφαρμογή",
    "email": "email",
    "inapp": "εφαρμογή",
    "bank": "αίτημα για τον τραπεζικό φάκελο",
    "voice": "ηχητικό",
    "push": "ειδοποίηση συσκευής",
    "webpush": "ειδοποίηση συσκευής",
}
ROLE = {
    "owner": "Ιδιοκτήτης",
    "helper": "Βοηθός",
    "representative": "Εκπρόσωπος",
    "employee": "Εργαζόμενος",
    "staff": "Γραφείο",
    "admin": "Διαχειριστής γραφείου",
}
RIGHT = {
    "reports": "αναφορές",
    "documents": "έγγραφα",
    "payroll": "μισθοδοσία",
    "messages": "μηνύματα",
    "tasks": "εκκρεμότητες",
    "updates": "ενημερώσεις",
    "decisions": "αποφάσεις",
    "approvals": "εγκρίσεις",
    "people": "άνθρωποι",
}
KEY_TYPE = {"pin": "PIN", "webauthn": "κλειδί πρόσβασης"}
JOB_KIND = {
    "publication_check": "Έλεγχος δημοσίευσης",
    "transcribe": "Απομαγνητοφώνηση",
    "draft_reply": "Πρόχειρη απάντηση",
    "match_update": "Ενημέρωση ανά πελάτη",
    "narrate": "Αφήγηση",
    "video": "Βίντεο",
    "voice_reply": "Ηχητική απάντηση",
}


# A file's type, as the folders badge it.
FILE_TYPE = {
    "application/pdf": ("PDF", "doc"),
    "text/html": ("HTML", "page"),
    "text/csv": ("CSV", "data"),
    "text/plain": ("TXT", "doc"),
    "application/json": ("JSON", "data"),
    "application/xml": ("XML", "data"),
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ("XLSX", "data"),
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ("DOCX", "doc"),
    "video/mp4": ("MP4", "video"),
    "image/png": ("PNG", "image"),
    "image/jpeg": ("JPG", "image"),
}


@register.filter
def file_type(mime):
    return FILE_TYPE.get(str(mime), (str(mime).rsplit("/", 1)[-1][:4].upper() or "?", ""))[0]


@register.filter
def file_family(mime):
    return FILE_TYPE.get(str(mime), ("", "audio" if str(mime).startswith("audio/") else "doc"))[1]


@register.filter
def status_label(value):
    return STATUS.get(str(value), str(value))


@register.filter
def upper_el(value):
    """Greek capitals carry no accents (Django's |upper keeps them): «Μάιος» is «ΜΑΪΟΣ», «Σεπτέμβριος» «ΣΕΠΤΕΜΒΡΙΟΣ».
    An accented vowel before ι or υ is said apart, so that ι or υ keeps a diaeresis."""
    import re
    import unicodedata

    text = re.sub("([άέόύ])([ιυ])", lambda m: m[1] + {"ι": "ϊ", "υ": "ϋ"}[m[2]], str(value))
    return unicodedata.normalize("NFC", unicodedata.normalize("NFD", text).replace("́", "")).upper()


# A state as the pages show it: an icon and words, never colour alone (DESIGN_BRIEF.md). The icons are the symbols
# base.html defines.
CHIP = {
    "act": ("i-alert", "Χρειάζεται ενέργεια"),
    "wait": ("i-clock", "Περιμένει το γραφείο"),
    "ok": ("i-check", "Ολοκληρώθηκε"),
    "late": ("i-late", "Εκπρόθεσμο"),
    "cancelled": ("i-info", "Ακυρώθηκε"),
    "proof": ("i-alert", "Ζητήθηκε αποδεικτικό"),  # drawn as "act": the client's move, in its own words
}


@register.simple_tag
def send_code():
    """A form that must not act twice carries the code this page was given: pressed again after a
    lost answer it is the same sending; a reload gets a new code, and the page shows what arrived. autocomplete off: a
    browser that restored the old code after a reload would refuse an edited message for good."""
    return format_html(
        '<input type="hidden" name="client_reference" value="{}" autocomplete="off">', uuid.uuid4()
    )


@register.simple_tag
def chip(kind, words=""):
    icon, label = CHIP[kind]
    return format_html(
        '<span class="chip {}"><svg class="icon" aria-hidden="true"><use href="#{}"></use></svg>{}</span>',
        "act" if kind == "proof" else kind,
        icon,
        words or label,
    )


@register.simple_tag
def tip(words, label="Τι σημαίνει αυτό;"):
    """An ⓘ beside a heading or a field: the explanation shows on hover, on keyboard focus and on a
    tap, instead of a paragraph on the page. Screen readers read it with the button."""
    import uuid

    ident = "tip-" + uuid.uuid4().hex[:10]
    return format_html(
        '<span class="tip"><button type="button" class="tip-button" aria-label="{}" aria-describedby="{}">'
        '<svg class="icon" aria-hidden="true"><use href="#i-info"></use></svg></button>'
        '<span class="tip-text" role="tooltip" id="{}">{}</span></span>',
        label,
        ident,
        ident,
        words,
    )


EMAIL_STATUS = {
    "sent": "Το email στάλθηκε",
    "local": "Δεν στάλθηκε email: η αποστολή δεν έχει ρυθμιστεί",
    "failed": "Το email δεν στάλθηκε",
    "unknown": "Δεν ξέρουμε αν έφτασε το email",
    "": "Χωρίς email",
}


@register.filter
def email_label(value):
    """What happened to an invitation's email (accounts.invitation_mail)."""
    return EMAIL_STATUS.get(str(value or ""), str(value))


@register.filter
def obligation_state(item):
    """Whose move it is: the client's, overdue once the time has passed; the office's once the client sent what was
    asked; the client's again, for the evidence only, when the office asked for that of a payment said made (never
    overdue: it is paid, as far as the client said); nobody's once the office completed it."""
    if item.status in {"complete", "cancelled"}:
        return "ok" if item.status == "complete" else "cancelled"
    if item.status == "received":
        return "wait"
    if item.status == "proof":
        return "proof"
    return "late" if item.due_at < timezone.now() else "act"


SOURCE = {
    "client": "από τον πελάτη",
    "staff": "από το γραφείο",
    "office": "από το γραφείο",
    "worker": "από το AI",
    "api": "από αυτοματισμό",
    "folder": "από φάκελο",
    "upload": "με ανέβασμα",
    "automation": "από το λογιστικό σύστημα",
    "epsilon": "από το Epsilon",
}


@register.filter
def scan_words(document, reader="client"):
    """A file that is not clean, in words: blocked, its check stopped for good (the worker died on it three times,
    documents.scan_interrupted: it stays closed and a new copy is the way back), or still being checked. The one
    wording of a file's check on every page."""
    from apps.documents.services import SCAN_STOPPED

    if document.scan_state == "rejected":
        return "Μπλοκαρίστηκε (ιός)"
    if document.scan_detail == SCAN_STOPPED:
        return "Ο έλεγχος ιών σταμάτησε· " + (
            "ζητήστε νέο αντίγραφο" if reader == "office" else "στείλτε το ξανά"
        )
    return "Ελέγχεται για ιούς"


@register.filter
def source_label(value):
    return SOURCE.get(str(value), str(value))


@register.filter
def script_checks_label(checks):
    """The scripted checks of a publication, in words."""
    if not isinstance(checks, dict) or not checks:
        return "Δεν έχουν τρέξει ακόμη."
    if checks.get("ok"):
        text = "Όλοι οι έλεγχοι πέρασαν (ΑΦΜ, περίοδος, ακεραιότητα, διπλότυπα, λέξεις δίπλα στο αρχείο)."
    else:
        text = "Πρόβλημα: " + reasons_label(",".join(checks.get("errors") or [])) + "."
    if checks.get("review_required"):
        text += " Χρειάζεται ματιά από άνθρωπο: " + reasons_label(",".join(checks["review_required"]))
        if checks.get("unsupported_amounts"):
            text += " (" + ", ".join(checks["unsupported_amounts"]) + ")"
        text += "."
    return text


@register.filter
def ai_checks_label(checks, status=""):
    """The AI check of a publication, in words (never the document's content). A report the scripted checks stopped
    never reaches the model, and does not wait for it."""
    if isinstance(checks, dict) and checks.get("skipped") == "media":
        return (
            "Δεν γίνεται: ένα βίντεο ή μια εικόνα δεν έχει κείμενο για το AI. Τον έλεγχο τον κάνει άνθρωπος, "
            "πριν από τη δημοσίευση."
        )
    if isinstance(checks, dict) and checks.get("skipped") == "scanned":
        return (
            "Δεν γίνεται: το PDF είναι εικόνα χωρίς κείμενο για το AI. Τον έλεγχο τον κάνει άνθρωπος, πριν από τη "
            "δημοσίευση."
        )
    if isinstance(checks, dict) and checks.get("skipped") == "ai_off":
        return "Δεν χρησιμοποιείται AI σε αυτή την εγκατάσταση. Τον έλεγχο τον κάνει άνθρωπος, πριν από τη δημοσίευση."
    if not isinstance(checks, dict) or not checks:
        if status == "ai_failed":
            return "Ο έλεγχος AI απέτυχε έπειτα από τρεις προσπάθειες. Πατήστε «Νέα προσπάθεια» στις Ειδοποιήσεις γραφείου."
        if status in {"", "received", "awaiting_ai"}:
            return "Σε αναμονή του ελέγχου AI."
        return "Δεν έγινε: οι αυτόματοι έλεγχοι σταμάτησαν το αρχείο πριν από το AI."
    if checks.get("confirmed") and checks.get("envelope_confirmed"):
        return f"Το AI επιβεβαίωσε ΑΦΜ {checks.get('afm') or '—'} και περίοδο {checks.get('period') or '—'}, και ότι οι λέξεις δίπλα στο αρχείο αφορούν τον ίδιο πελάτη."
    if checks.get("confirmed"):
        return "Το AI επιβεβαίωσε ΑΦΜ και περίοδο, αλλά όχι τις λέξεις δίπλα στο αρχείο."
    return "Το AI δεν επιβεβαίωσε ότι το αρχείο ανήκει σε αυτόν τον πελάτη."


@register.filter
def role_label(value):
    return ROLE.get(str(value), str(value))


@register.filter
def rights_label(values):
    return ", ".join(RIGHT.get(str(v), str(v)) for v in (values or []))


@register.filter
def right_label(value):
    return RIGHT.get(str(value), str(value))


@register.filter
def key_type_label(value):
    return KEY_TYPE.get(str(value), str(value))


@register.filter
def job_label(value):
    return JOB_KIND.get(str(value), str(value))


@register.filter
def channel_label(value):
    return CHANNEL.get(str(value), str(value))


@register.filter
def local_time(value):
    """An ISO string or datetime, shown as Athens time: 14/10/2026 12:46."""
    moment = parse_datetime(value) if isinstance(value, str) else value
    if not isinstance(moment, datetime):
        return value
    if timezone.is_naive(moment):
        moment = timezone.make_aware(moment, UTC)
    return timezone.localtime(moment).strftime("%d/%m/%Y %H:%M")


ALERT = {
    "publication_stalled": "Δημοσίευση σε αναμονή",
    "publication_exception": "Δημοσίευση με πρόβλημα",
    "publication_review": "Δημοσίευση προς έλεγχο",
    "scan_unavailable": "Ο έλεγχος ιών δεν ολοκληρώθηκε",
    "delivery_unknown": "Άγνωστη παράδοση ειδοποίησης",
    "delivery_undelivered": "Ειδοποίηση που δεν παραδόθηκε",
    "obligation_overdue": "Εκπρόθεσμη υποχρέωση",
    "device_request": "Αίτημα για νέα συσκευή",
    "invitation_reused": "Σύνδεσμος ενεργοποίησης ξαναχρησιμοποιήθηκε",
    "archive_behind": "Το αρχείο του γραφείου καθυστερεί",
    "scan_stopped": "Αρχείο κλειστό: ο έλεγχος ιών σταμάτησε",
}
REASON = {
    "afm_missing": "το αρχείο δεν γράφει τον ΑΦΜ του πελάτη (στο όνομα ή μέσα, π.χ. «Α.Φ.Μ.: …»)· ένα PDF που είναι "
    "εικόνα τον θέλει στο όνομα, π.χ. 123456789_2026-09_ΑΠΔ.pdf",
    "afm_mismatch": "το αρχείο γράφει άλλον ΑΦΜ",
    "period_missing": "το αρχείο δεν γράφει την περίοδο (στο όνομα, π.χ. 2026-09, ή μέσα, π.χ. «9/2026» ή «ΣΕΠΤΕΜΒΡΙΟΣ 2026»)",
    "period_mismatch": "το όνομα του αρχείου γράφει άλλη περίοδο",
    "integrity_mismatch": "το αρχείο άλλαξε στη μεταφορά",
    "duplicate": "έχει ήδη σταλεί",
    "envelope_foreign_afm": "ο τίτλος ή οι λέξεις δίπλα στο αρχείο γράφουν άλλον ΑΦΜ",
    "storage_or_integrity_error": "το αρχείο δεν διαβάστηκε από την αποθήκευση",
    "invalid_file": "μη αποδεκτός τύπος αρχείου",
    "extraction_or_integrity_failed": "δεν διαβάστηκε το περιεχόμενο· στείλτε νέο αντίγραφο, π.χ. ως απλό PDF",
    "dgx_pending": "περιμένει τον έλεγχο AI",
    "dgx_failed": "ο έλεγχος AI απέτυχε έπειτα από τρεις προσπάθειες",
    "scan_pending": "περιμένει τον έλεγχο ιών",
    "new_or_replacement_device": "νέα ή αντικατάσταση συσκευής",
    "active_script": "περιέχει κώδικα",
    "embedded_media": "περιέχει ενσωματωμένα μέσα",
    "css_generated_text": "περιέχει κείμενο από στυλ",
    "unread_shown_text": "δείχνει αρίθμηση ή κείμενο που δεν διαβάζεται αυτόματα",
    "css_unreadable": "τα στυλ της σελίδας δεν διαβάζονται αυτόματα",
    "unparseable_html": "η σελίδα δεν διαβάζεται αυτόματα",
    "pdf_annotations": "το PDF έχει σχόλια ή σημάνσεις",
    "pdf_form": "το PDF έχει πεδία φόρμας",
    "pdf_actions": "το PDF έχει κώδικα ή αυτόματες ενέργειες",
    "pdf_images": "το PDF περιέχει εικόνες που δεν καλύπτει ο έλεγχος κειμένου· διαβάστε όλες τις σελίδες και "
    "ελέγξτε ότι αφορούν αυτόν τον πελάτη και αυτή την περίοδο",
    "pdf_coverage_unchecked": "το PDF ελέγχθηκε με παλαιότερο έλεγχο περιεχομένου· ελέγξτε όλες τις σελίδες πριν τη δημοσίευση",
    "text_beyond_ai_limit": "το κείμενο είναι μεγαλύτερο από όσο διαβάζει ο έλεγχος AI",
    "ai_off_review": "δεν γίνεται έλεγχος AI· διαβάστε το ολόκληρο και ότι αφορά αυτόν τον πελάτη και αυτή την περίοδο",
    "media_review": "είναι βίντεο ή εικόνα· δείτε το ολόκληρο και ότι αφορά αυτόν τον πελάτη",
    "scanned_review": "το PDF είναι εικόνα χωρίς κείμενο (π.χ. ΑΠΔ από «Microsoft Print to PDF»)· διαβάστε το ολόκληρο "
    "και ότι αφορά αυτόν τον πελάτη και αυτή την περίοδο",
    "ocr_review": "το PDF είναι εικόνα· η εφαρμογή διάβασε τα γράμματά του (OCR) για τους ελέγχους και το AI, αλλά "
    "μπορεί να μπέρδεψε ψηφία· συγκρίνετε ΑΦΜ, περίοδο και ποσά με την εικόνα",
    "check_failed": "ο έλεγχος δεν πέρασε· δείτε τη δημοσίευση",
    "envelope_changed": "τα στοιχεία της δημοσίευσης άλλαξαν μετά τον αρχικό έλεγχο",
    "ai_conflicts": "ο έλεγχος AI εντόπισε ασυμφωνία στο περιεχόμενο",
    "ai_afm_mismatch": "ο έλεγχος AI διάβασε άλλον ΑΦΜ στο αρχείο",
    "ai_period_mismatch": "ο έλεγχος AI διάβασε άλλη περίοδο στο αρχείο",
    "ai_unconfirmed": "ο έλεγχος AI δεν επιβεβαίωσε ότι το αρχείο ανήκει σε αυτόν τον πελάτη",
    "ai_words_unconfirmed": "ο έλεγχος AI δεν επιβεβαίωσε τις λέξεις δίπλα στο αρχείο (τίτλος, περίληψη, νούμερα)",
    "scanner_unavailable": "ο έλεγχος ιών δεν απαντά",
    "scanner_error": "ο έλεγχος ιών απέτυχε",
    "scan_stopped": "ο έλεγχος ιών σταμάτησε τρεις φορές σε αυτό το αρχείο και δεν ξαναγίνεται· το αρχείο μένει "
    "κλειστό. Στείλτε νέο αντίγραφο, π.χ. ως απλό PDF ή μικρότερο",
    "malware_found": "βρέθηκε ιός· το αρχείο απορρίφθηκε",
    "file_rejected": "το αρχείο απορρίφθηκε στον έλεγχο ιών",
    # Refusals: no button publishes these, so each says what to send instead (it read "check it by eye").
    "pdf_requires_manual_review": "το PDF ζητά κωδικό για να ανοίξει, έχει πάνω από 100 σελίδες ή πολύ βαθιούς "
    "σελιδοδείκτες· στείλτε αντίγραφο χωρίς κωδικό ή μικρότερο",
    "workbook_requires_manual_review": "το λογιστικό φύλλο είναι πολύ μεγάλο ή έχει φωνητικό οδηγό· "
    "στείλτε το ως PDF ή χωρίστε το",
    "format_requires_manual_review": "η μορφή δεν διαβάζεται αυτόματα· στείλτε το ως PDF",
    "missing_or_oversized_extracted_text": "το αρχείο δεν έχει κείμενο που διαβάζεται (π.χ. σάρωση χωρίς OCR) ή έχει "
    "υπερβολικά πολύ· στείλτε αντίγραφο με κείμενο ή μικρότερο",
    "embedded_object_requires_manual_review": "το αρχείο περιέχει ενσωματωμένο αρχείο ή αντικείμενο (π.χ. τα δεδομένα "
    "γραφήματος του Word)· στείλτε το ως PDF",
    "export_business_or_period_mismatch": "η εξαγωγή αριθμών είναι άλλου πελάτη ή άλλης περιόδου",
    "missing_or_formula_value": "η εξαγωγή αριθμών έχει κενό ή τύπο αντί για τιμή",
    "ambiguous_export_column": "η εξαγωγή αριθμών έχει δύο στήλες με το ίδιο όνομα· κάθε στήλη που διαβάζεται "
    "πρέπει να υπάρχει μία φορά",
    "export_row_shape": "η εξαγωγή αριθμών έχει γραμμή με περισσότερες ή λιγότερες τιμές από τις επικεφαλίδες της "
    "(π.χ. δεκαδικά με κόμμα σε αρχείο που χωρίζει τις στήλες με κόμμα)· διορθώστε την εξαγωγή και στείλτε ξανά",
    "office_container_mismatch": "το αρχείο Office δεν είναι αυτό που δηλώνει",
    "metadata_unreadable": "τα στοιχεία της δημοσίευσης δεν διαβάζονται",
    "stored_file_integrity_failure": "το αποθηκευμένο αρχείο δεν ταιριάζει με το αποτύπωμά του",
    "file_type_or_size": "μη αποδεκτός τύπος ή μέγεθος αρχείου",
    "file_signature_mismatch": "η κατάληξη δεν ταιριάζει με το περιεχόμενο",
    "too_large": "το αρχείο είναι πολύ μεγάλο",
    "archive_limits": "το συμπιεσμένο αρχείο ξεπερνά τα όρια",
    "archive_corrupt": "το αρχείο είναι κατεστραμμένο",
    "invalid_period": "μη έγκυρη περίοδος",
    "invalid_afm": "μη έγκυρος ΑΦΜ",
    "publication_metadata_incomplete": "λείπουν στοιχεία της δημοσίευσης",
    "rendered_review_required": "χρειάζεται έλεγχος της εμφάνισης",
    "amounts_not_in_document": "ποσά στο κείμενο δίπλα στο αρχείο δεν βρέθηκαν μέσα στο αρχείο",
    "archive_missing_items": "πέρασαν οι 30 ημέρες, αλλά το αρχείο του γραφείου δεν τα έχει παραλάβει όλα· ελέγξτε το πρόγραμμα συγχρονισμού. Κλείνει μόνο του όταν τα παραλάβει",
    # An AI job's end, on the management page.
    "lease_expired": "το AI δεν απάντησε εγκαίρως",
    "source_changed": "οι πηγές της άλλαξαν πριν εκτελεστεί",
    "model_processing_failed": "το AI δεν μπόρεσε να την επεξεργαστεί",
    "worker_processing_failed": "το AI απέτυχε να την εκτελέσει",
    "relay_deadline": "πέρασαν οι 30 ημέρες πριν εκτελεστεί",
    "gateway_timeout": "η σύνδεση με το AI έληξε",
}
SUBJECT = {
    "submission": "δημοσίευση",
    "document": "έγγραφο",
    "notification": "ειδοποίηση",
    "obligation": "υποχρέωση",
    "membership": "πρόσβαση",
    "invitation": "σύνδεσμος ενεργοποίησης",
    "device": "συσκευή",
    "business": "επιχείρηση",
}
ACTION = {
    "retry": "Νέα προσπάθεια",
    "resolve": "Επιλύθηκε",
    "confirm_delivered": "Παραδόθηκε",
    "resend": "Νέα αποστολή",
    "abandon": "Εγκατάλειψη",
    "cleared": "Έκλεισε μόνο του",
}


@register.filter
def alert_label(value):
    return ALERT.get(str(value), str(value))


# Each office alert in words: its group, which sets how
# it is shown, what happened, and what the office does about it.
ALERT_GROUPS = [
    ("file", "Αναφορές"),
    ("deadline", "Προθεσμίες"),
    ("account", "Συσκευές και πρόσβαση"),
    ("message", "Ειδοποιήσεις προς τον πελάτη"),
    ("problem", "Σύστημα"),
]
ALERT_GUIDE = {
    "publication_exception": (
        "file",
        "Μια αναφορά δεν πέρασε τους ελέγχους και ο πελάτης δεν τη βλέπει.",
        "Διορθώστε το αρχείο σύμφωνα με τον λόγο και στείλτε το ξανά από τις «Αναφορές». Μετά "
        "πατήστε «Επιλύθηκε».",
    ),
    "publication_review": (
        "file",
        "Μια αναφορά πέρασε τους ελέγχους, αλλά περιέχει κάτι που πρέπει να δει άνθρωπος.",
        "Ανοίξτε την από τις «Αναφορές», δείτε πώς εμφανίζεται και δημοσιεύστε την με σημείωση.",
    ),
    "publication_stalled": (
        "file",
        "Μια αναφορά περιμένει πολλή ώρα σε έναν έλεγχο (ιών ή AI).",
        "Πατήστε «Νέα προσπάθεια». Αν σταματήσει ξανά, ελέγξτε ότι λειτουργούν ο έλεγχος ιών και "
        "ο υπολογιστής AI.",
    ),
    "scan_unavailable": (
        "file",
        "Ο έλεγχος ιών δεν απάντησε, οπότε ένα αρχείο περιμένει.",
        "Πατήστε «Νέα προσπάθεια» όταν ο έλεγχος ιών λειτουργεί ξανά.",
    ),
    "scan_stopped": (
        "file",
        "Ο έλεγχος ιών σταμάτησε τρεις φορές σε ένα αρχείο του πελάτη και δεν θα ξαναγίνει. Το "
        "αρχείο μένει κλειστό: δεν ανοίγει για κανέναν, ούτε για το γραφείο.",
        "Ζητήστε από τον πελάτη να το στείλει ξανά, π.χ. ως απλό PDF ή μικρότερο. Μετά πατήστε «Επιλύθηκε».",
    ),
    "obligation_overdue": (
        "deadline",
        "Μια προθεσμία του πελάτη πέρασε χωρίς να απαντήσει.",
        "Τηλεφωνήστε στον πελάτη. Όταν τακτοποιηθεί, ολοκληρώστε την προθεσμία και πατήστε «Επιλύθηκε».",
    ),
    "device_request": (
        "account",
        "Ο πελάτης ζήτησε από την εφαρμογή σύνδεσμο για νέα συσκευή.",
        "Επιβεβαιώστε τηλεφωνικά ότι το ζήτησε το ίδιο το πρόσωπο. Μετά εκδώστε τον σύνδεσμο από το "
        "«Άνθρωποι & συσκευές» και πατήστε «Επιλύθηκε».",
    ),
    "invitation_reused": (
        "account",
        "Ένας σύνδεσμος ενεργοποίησης που είχε ήδη χρησιμοποιηθεί άνοιξε ξανά.",
        "Ρωτήστε το πρόσωπο αν το άνοιξε το ίδιο. Αν όχι, κλειδώστε τη συσκευή από το «Άνθρωποι & "
        "συσκευές» και επικοινωνήστε με τον πελάτη.",
    ),
    "delivery_unknown": (
        "message",
        "Δεν ξέρουμε αν έφτασε μια ειδοποίηση προς τον πελάτη.",
        "Ρωτήστε τον πελάτη. Αν την πήρε, «Παραδόθηκε»· αλλιώς «Νέα αποστολή».",
    ),
    "delivery_undelivered": (
        "message",
        "Μια ειδοποίηση προς τον πελάτη δεν παραδόθηκε.",
        "Ελέγξτε τη διεύθυνση και πατήστε «Νέα αποστολή», ή «Εγκατάλειψη» αν δεν χρειάζεται πια.",
    ),
    "archive_behind": (
        "problem",
        "Το αρχείο του γραφείου δεν έχει κρατήσει ακόμη αντίγραφο από όλα.",
        "Κλείνει μόνο του όταν ολοκληρωθεί. Αν μείνει πάνω από μία ημέρα, ελέγξτε τον υπολογιστή του "
        "αρχείου.",
    ),
}


@register.filter
def alert_guide(kind):
    group, what, todo = ALERT_GUIDE.get(str(kind), ("problem", "", ""))
    return {"group": group, "label": dict(ALERT_GROUPS)[group], "what": what, "todo": todo}


@register.filter
def reasons_label(value):
    """A comma-separated list of check codes, in words."""
    return "; ".join(
        REASON.get(code) or CHANNEL.get(code) or code for code in str(value or "").split(",") if code
    )


@register.filter
def subject_label(value):
    return SUBJECT.get(str(value), str(value))


@register.filter
def action_label(value):
    return ACTION.get(str(value), str(value))


@register.filter
def amount(figure):
    """A figure as Greek readers write it: 48.210,40 € (euro amounts), 12,5 % or 3 τεμ. otherwise."""
    from decimal import Decimal, InvalidOperation

    unit = str(figure.get("unit") or "")
    try:
        value = Decimal(str(figure.get("value")))
    except (InvalidOperation, ValueError):
        return f"{figure.get('value')} {unit}".strip()
    places = 2 if unit == "EUR" else max(0, -value.normalize().as_tuple().exponent)
    text = f"{value:,.{places}f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return f"{text} {'€' if unit == 'EUR' else unit}".strip()


@register.filter
def euro(value):
    """An amount in euro as Greek readers write it: 1.234,56 €, a loss with a minus sign: −1.234,56 €."""
    from decimal import Decimal, InvalidOperation

    try:
        value = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return ""
    text = f"{abs(value):,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    sign = "\u2212" if value < 0 else ""
    return f"{sign}{text}\u00a0€"


@register.filter
def euro_plain(value):
    """The amount as an e-banking field takes it: 1234,56."""
    from decimal import Decimal, InvalidOperation

    try:
        return f"{Decimal(str(value)):.2f}".replace(".", ",")
    except (InvalidOperation, ValueError):
        return ""


@register.filter
def code_groups(value):
    """A payment code in fours, as banks print it: RF18 5390 0754 7034."""
    value = str(value or "")
    return " ".join(value[i : i + 4] for i in range(0, len(value), 4))


# A web address in a message: http or https, up to the first space, quote, bracket of a tag, backslash or character
# that hides or turns text around (zero-width, soft-hyphen, BOM and direction marks).
WEB_ADDRESS = re.compile(
    r"https?://[^\s<>\"'«»“”‘’„‟‚‛—–\\\x00-\x1f\x7f\u00ad\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]+",
    re.IGNORECASE,
)


def _web_address(raw):
    """The address without the punctuation of the sentence around it, or "" when it is not one to link: no host, or
    a name before an @ (https://bank.gr@other.example opens other.example)."""
    while raw and (
        raw[-1] in ".,;:!?·…—–"
        or (raw[-1] == ")" and raw.count(")") > raw.count("("))
        or (raw[-1] == "]" and raw.count("]") > raw.count("["))
    ):
        raw = raw[:-1]
    try:
        parts = urlsplit(raw)
        parts.port  # a port that is no number is refused here
        return raw if parts.hostname and "@" not in parts.netloc else ""
    except ValueError:
        return ""


def _origin_key(parts):
    """Normalised (scheme, host, port) as the Windows app compares them (default port 443/80 folded)."""
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    default_port = 443 if scheme == "https" else 80 if scheme == "http" else None
    return scheme, host, parts.port or default_port


@register.filter
def linked(value):
    """A message's words with each web address in them as a link, everything else escaped as text.
    The link shows the address it opens, whole. Another
    site opens in a new window, which the Windows app hands to the computer's browser ; a
    page of this app opens where the person is, signed in."""
    text, out, at = str(value or ""), [], 0
    own_origin = _origin_key(urlsplit(settings.PUBLIC_ORIGIN))
    for found in WEB_ADDRESS.finditer(text):
        address = _web_address(found.group())
        if not address:
            continue
        out.append(escape(text[at : found.start()]))
        there = urlsplit(address)
        if _origin_key(there) == own_origin:
            out.append(format_html('<a href="{}">{}</a>', address, address))
        else:
            out.append(
                format_html('<a href="{}" target="_blank" rel="noopener noreferrer">{}</a>', address, address)
            )
        at = found.start() + len(address)
    out.append(escape(text[at:]))
    return mark_safe("".join(out))


MONTHS = [
    "Ιανουάριος",
    "Φεβρουάριος",
    "Μάρτιος",
    "Απρίλιος",
    "Μάιος",
    "Ιούνιος",
    "Ιούλιος",
    "Αύγουστος",
    "Σεπτέμβριος",
    "Οκτώβριος",
    "Νοέμβριος",
    "Δεκέμβριος",
]


@register.filter
def period_label(value):
    """2026-09 → Σεπτέμβριος 2026, 2026-Q3 → Γ΄ τρίμηνο 2026, 2026 → Χρήση 2026."""
    year, _, part = str(value or "").partition("-")
    if not part:
        return f"Χρήση {year}" if year.isdigit() else (value or "—")
    if part.startswith("Q") and part[1:] in {"1", "2", "3", "4"}:
        return f"{'ΑΒΓΔ'[int(part[1]) - 1]}΄ τρίμηνο {year}"
    return f"{MONTHS[int(part) - 1]} {year}" if part.isdigit() and 1 <= int(part) <= 12 else value


@register.simple_tag
def request_chip(line, office=False):
    """A document the office asked for (obligations/document_requests.py): the client's move while open, late past its
    date; the office's once the client sent files or said «Δεν υπάρχει»; nobody's once the office closed it. While
    the files sent are all still being checked for viruses it is nobody's yet. One the office closed because
    it needs it no longer says so: nothing was received for it."""
    if line.status == "closed":
        return chip("ok", "Δεν χρειάζεται πια" if line.closed_as == "dropped" else "Έκλεισε")
    if line.status == "open":
        return chip("late") if line.late else chip("wait", "Περιμένει τον πελάτη") if office else chip("act")
    if getattr(line, "checking", False):
        return chip("wait", "Ελέγχεται")
    return chip("act" if office else "wait", "Δεν υπάρχει" if line.status == "missing" else "Στάλθηκε")
