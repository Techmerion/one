"""Office side: firm staff, client provisioning, staff-to-business assignment and office alerts.

Authorization model:
- Office capability lives in FirmStaff (per firm, re-read on every request by core/policy.py).
- Access to one client's data still needs an office Membership on that business, assigned explicitly by a firm
  admin, and a live device of that person. Client owners can never grant office roles (accounts.services.invite).
- Firm admins act only on their own firm's businesses and staff; every business change takes that business's
  write lock first and lands in its audit chain. Firm-level changes land in FirmEvent (append-only).
"""

import uuid
from datetime import timedelta
from django.db import IntegrityError, transaction
from django.http import Http404
from django.utils import timezone
from core.errors import DomainError
from core.policy import RIGHTS, OFFICE, staff_rights
from core.runtime import encrypt_text
from core.tenancy import tenant_context
from core.validation import afm as check_afm, email_address, kad_codes, text
from apps.audit.services import lock_audit_chain, record
from .models import Firm, FirmStaff, FirmEvent, Business, BusinessSettings, Membership, OfficeAlert


def firm_staff(user, admin=False):
    rows = list(FirmStaff.objects.filter(person=user, active=True).select_related("firm")[:2])
    if len(rows) != 1 or (admin and rows[0].role != "admin"):
        # Zero rows: not office staff. Two rows: one person in two firms is not supported yet; refuse, never guess.
        raise DomainError("office_admin_required" if admin else "office_required", status=403)
    return rows[0]


def firm_admin_locked(actor, device=None):
    """Call inside a transaction, before any other lock. Every firm mutation takes the Firm row first (lock order:
    firm, then a business), then reads the actor's device and FirmStaff row again: a deactivation, demotion or
    device revocation that committed while this request waited wins over the checks made before the lock."""
    from apps.accounts.models import Device

    before = firm_staff(actor, admin=True)
    Firm.objects.select_for_update(no_key=True).get(id=before.firm_id)
    if (
        device is not None
        and not Device.objects.filter(id=device.id, person=actor, revoked_at__isnull=True).exists()
    ):
        raise DomainError("device_revoked", status=401)
    admin = firm_staff(actor, admin=True)
    if admin.firm_id != before.firm_id:
        raise DomainError("office_admin_required", status=403)
    return admin


def _person(email):
    from apps.accounts.models import Person

    person, created = Person.objects.get_or_create(email=email, defaults={"username": uuid.uuid4().hex})
    if created:
        person.set_unusable_password()
        person.save(update_fields=["password"])
    return person


def provision_business(actor, device, name, afm, owner_email, kads=None):
    """Create a client business in the admin's firm, give the admin office access to it from this device, and
    invite its owner. Returns (business, invitation, token); the token is shown once, never stored."""
    firm_staff(actor, admin=True)
    check_afm(afm)
    owner_email = email_address(owner_email)
    business_id = uuid.uuid4()
    with tenant_context(business_id, actor.pk):
        admin = firm_admin_locked(actor, device)
        try:
            with transaction.atomic():
                # The KAD codes as update matching reads them: one it cannot read failed every match (id-4).
                business = Business.objects.create(
                    id=business_id,
                    firm=admin.firm,
                    name=text(name, 180),
                    afm=afm,
                    kads=kad_codes(list(kads or [])),
                )
        except IntegrityError:
            raise DomainError("business_exists", "Υπάρχει ήδη πελάτης με αυτό το ΑΦΜ.", 409)
        lock_audit_chain()
        BusinessSettings.objects.create(channels=["inapp", "email"])
        record("business.provisioned", business.id, actor)
        # Every member of staff handles every client, its creator included: each
        # active member of staff gets it on every device they have now.
        # The person's row first, as assign_staff and an activation take it; the creator's device is proved again under
        # it, so a replacement that committed first refuses this, and one that waits carries the new client over.
        from apps.accounts.models import Device, Person
        from apps.notifications.security import recorded

        for staff in (
            FirmStaff.objects.filter(firm=admin.firm, active=True).select_related("person").order_by("id")
        ):
            Person.objects.select_for_update(no_key=True).filter(pk=staff.person_id).first()
            if (
                staff.person_id == actor.pk
                and not Device.objects.filter(id=device.id, revoked_at__isnull=True).exists()
            ):
                raise DomainError("device_revoked", status=401)
            member = Membership.objects.create(
                person_id=staff.person_id,
                rights=staff_rights(staff.role),  # payroll is opt-in (core/policy.py)
                role="admin" if staff.role == "admin" else "staff",
            )
            devices = list(Device.objects.filter(person_id=staff.person_id, revoked_at__isnull=True))
            # A security change of the client (notifications/security.py): its owner, invited below, has not opened it
            # yet, so nobody is told; «Πρόσφατες αλλαγές» shows them who of the office has had access from the start.
            recorded(
                "office.assigned",
                member.id,
                actor,
                "office_access_given",
                staff.person,
                {
                    "role": member.role,
                    "rights": member.rights,
                    "changed": False,
                    "devices": len(devices),
                    "default": True,
                },
            )
        _add_to_following_credentials(admin.firm_id, business.id)
        from apps.accounts.services import invite

        invitation, token = invite(actor, owner_email, "owner", sorted(RIGHTS))
        from core.digest import refresh_after_change

        refresh_after_change()  # the new client on every member of staff's start page (core/digest.py)
    return business, invitation, token


def _add_to_following_credentials(firm_id, business_id):
    """Worker credentials that follow this firm serve the new business too (worker:claim only, see
    issue_service_key)."""
    from apps.accounts.models import ServiceCredential

    for credential in (
        ServiceCredential.objects.select_for_update()
        .filter(follows_firm=firm_id, revoked_at__isnull=True, expires_at__gt=timezone.now())
        .order_by("id")
    ):
        if credential.scopes != ["worker:claim"]:
            continue  # never widen a publishing credential
        if str(business_id) not in credential.business_ids:
            credential.business_ids = [*credential.business_ids, str(business_id)]
            credential.save(update_fields=["business_ids"])
            record(
                "service_credential.business_added",
                credential.id,
                None,
                {"business": str(business_id)},
                "system",
            )


def add_staff(actor, email, role="staff", device=None):
    """Adds a NEW staff member only. An existing row is never changed here: a deactivated person comes back only
    through reinstate_staff, an explicit, separately audited action (a stale request cannot re-enable anyone)."""
    if role not in {"staff", "admin"}:
        raise DomainError("invalid_office_role")
    firm_staff(actor, admin=True)
    person = _person(email_address(email))
    if person.agent:  # the office's assistant comes only with a key (apps/businesses/assistant.py)
        raise DomainError("assistant_not_staff_by_email", "Αυτό το email ανήκει στον βοηθό γραφείου.", 409)
    try:
        with transaction.atomic():
            admin = firm_admin_locked(actor, device)
            existing = FirmStaff.objects.filter(firm=admin.firm, person=person).first()
            if existing:
                raise DomainError(
                    "staff_exists" if existing.active else "staff_inactive_use_reinstate",
                    "Το πρόσωπο υπάρχει ήδη στο γραφείο.",
                    409,
                )
            if FirmStaff.objects.filter(person=person, active=True).exists():
                # One active firm per person: a second affiliation would lock the person out of both.
                raise DomainError(
                    "person_active_in_other_firm", "Το πρόσωπο είναι ήδη ενεργό σε άλλο γραφείο.", 409
                )
            # An email a client's link already reached stays a client account: whoever held that link activated its
            # devices, and the firm's own pages trust every device of a staff member. The person's row is
            # locked first, as in activation: whichever of the two commits first, the other sees it.
            from apps.accounts.models import Invitation, Person

            Person.objects.select_for_update(no_key=True).filter(pk=person.pk).first()
            if Invitation.objects.filter(person=person).exclude(role__in=OFFICE).exists():
                raise DomainError(
                    "person_has_client_account",
                    "Αυτό το email ανήκει σε λογαριασμό πελάτη. Χρησιμοποιήστε το email του γραφείου.",
                    409,
                )
            with transaction.atomic():
                staff = FirmStaff.objects.create(firm=admin.firm, person=person, role=role)
            FirmEvent.objects.create(
                firm=admin.firm, actor=actor, action="staff.added", subject=str(staff.id)
            )
    except IntegrityError:  # a concurrent add in another firm won (businesses_firmstaff_one_active_firm)
        raise DomainError("person_active_in_other_firm", "Το πρόσωπο είναι ήδη ενεργό σε άλλο γραφείο.", 409)
    return staff


def reinstate_staff(actor, staff_id, role=None, device=None):
    """Re-enable a deactivated staff member of the admin's own firm (never oneself). Their business assignments
    stay as they were: each client's access is still decided by its Membership."""
    if role is not None and role not in {"staff", "admin"}:
        raise DomainError("invalid_office_role")
    try:
        with transaction.atomic():
            admin = firm_admin_locked(actor, device)
            staff = FirmStaff.objects.select_for_update().filter(id=staff_id, firm=admin.firm).first()
            if not staff:
                raise Http404
            if staff.person_id == actor.pk:
                raise DomainError("cannot_reinstate_self", status=409)
            if staff.active:
                raise DomainError("staff_already_active", status=409)
            if (
                role == "admin" and staff.person.agent
            ):  # its keys say what it may do; never the firm's administration
                raise DomainError("assistant_never_admin", "Ο βοηθός γραφείου δεν γίνεται διαχειριστής.", 409)
            staff.active = True
            previous = staff.role
            if role:
                staff.role = role
            with transaction.atomic():
                staff.save(update_fields=["role", "active", "updated_at"])
            FirmEvent.objects.create(
                firm=admin.firm, actor=actor, action="staff.reinstated", subject=str(staff.id)
            )
            if staff.role != previous:
                _assignments_follow(actor, staff)
    except IntegrityError:
        raise DomainError("person_active_in_other_firm", "Το πρόσωπο είναι ήδη ενεργό σε άλλο γραφείο.", 409)
    return staff


def _assignments_follow(actor, staff):
    """After a reinstatement changed the firm role, each assignment takes it, as a new assignment would: a former
    administrator reinstated as staff kept 'admin' memberships, which open nothing without the firm role. Inside the
    reinstatement's transaction, under the firm lock (lock order: firm, then each business): a second reinstatement
    waits for this one, and a failure leaves the firm role unchanged too."""
    from core.tenancy import identity_context

    with identity_context(staff.person_id):
        businesses = list(
            Membership.unscoped.filter(person_id=staff.person_id, role__in=OFFICE)
            .exclude(role=staff.role)
            .values_list("business_id", flat=True)
        )
    for business_id in businesses:
        with tenant_context(business_id, actor.pk):
            lock_audit_chain()
            if not Business.objects.filter(id=business_id, firm_id=staff.firm_id).exists():
                continue
            for member in Membership.objects.filter(person_id=staff.person_id, role__in=OFFICE).exclude(
                role=staff.role
            ):
                member.role = staff.role
                member.save(update_fields=["role", "updated_at"])
                record("office.role_followed", member.id, actor, {"role": staff.role})


def deactivate_staff(actor, staff_id, device=None):
    """Takes effect on the next request everywhere: every office check re-reads FirmStaff."""
    firm_staff(actor, admin=True)
    with transaction.atomic():
        admin = firm_admin_locked(actor, device)
        staff = FirmStaff.objects.select_for_update().filter(id=staff_id, firm=admin.firm).first()
        if not staff:
            raise Http404
        if staff.person_id == actor.pk:
            raise DomainError("cannot_deactivate_self", status=409)
        staff.active = False
        staff.save(update_fields=["active", "updated_at"])
        FirmEvent.objects.create(
            firm=admin.firm, actor=actor, action="staff.deactivated", subject=str(staff.id)
        )
    return staff


def lock_staff_device(actor, staff_id, device_id, device=None):
    """«Κλείδωμα» of one device of a member of staff, by an office administrator from «Προσωπικό». As a client's lock
    (accounts.services.revoke_device) it stops the device everywhere, with its push links and the person's links that
    could still make a device. The office's devices are the office's matter: the firm's log records it, not its
    clients. Locked already: the same answer."""
    from apps.accounts.models import Device
    from apps.accounts.services import _lock_side_channels, cancel_enrolling

    with transaction.atomic():
        admin = firm_admin_locked(actor, device)
        staff = FirmStaff.objects.filter(id=staff_id, firm=admin.firm).first()
        target = Device.objects.filter(id=device_id, person_id=staff.person_id).first() if staff else None
        if not target:
            raise Http404  # never confirm another firm's staff or device
        if not target.revoked_at:
            # The links first, then the device, in the order an activation takes them.
            cancel_enrolling(staff.person_id, timezone.now())
            target = Device.objects.select_for_update(no_key=True).get(id=target.id)
        if target.revoked_at:
            return target
        now = timezone.now()
        for binding in _lock_side_channels(target):
            binding.revoked_at = now
            binding.save(update_fields=["revoked_at"])
        target.revoked_at = now
        target.save(update_fields=["revoked_at"])
        FirmEvent.objects.create(
            firm=admin.firm, actor=actor, action="staff.device_locked", subject=str(target.id)
        )
    return target


def _assignable(actor, staff_id, business_id, device=None):
    """Call under the business write lock. Everything is re-read here, including the acting device: a revocation
    that committed while this request waited for the lock must win over the checks made before it."""
    from apps.accounts.models import Device

    if (
        device is not None
        and not Device.objects.filter(id=device.id, person=actor, revoked_at__isnull=True).exists()
    ):
        raise DomainError("device_revoked", status=401)
    admin = firm_staff(actor, admin=True)
    staff = (
        FirmStaff.objects.filter(id=staff_id, firm=admin.firm, active=True).select_related("person").first()
    )
    business = Business.objects.filter(id=business_id).first()  # inside the business's tenant context
    if not staff or not business or business.firm_id != admin.firm_id:
        raise Http404  # never confirm that another firm's business or staff member exists
    return admin, staff


ACCESS_CHANGED = (
    "Η πρόσβαση αυτού του ατόμου άλλαξε στο μεταξύ από άλλον. Ανανεώστε τη σελίδα και δοκιμάστε ξανά."
)


def access_seen(member):
    """What a person's rights form showed when its page was made: their role, whether the access is live and their
    rights; nothing for a person with no access here. The form sends it back, and one that no longer matches was
    opened before someone else's change: saved, it sent every box as the old page showed it and gave back a right,
    or a client, that another owner or administrator had just taken away."""
    return f"{member.role}:{int(member.active)}:{','.join(sorted(member.rights))}" if member else ""


def assign_staff(actor, staff_id, business_id, rights, device=None, invite=True, seen=None):
    """Give a firm staff member office access to one client: their devices open it as they open every client of
    theirs; a person without one gets an invitation to activate a device (returned token, shown once). `device` is the
    acting admin's device, re-checked under the lock. `seen`: what the client page's form showed (access_seen), from
    the page only; a form that saw another state changes nothing."""
    from apps.accounts.models import Device, Person

    if not set(rights) <= RIGHTS:
        raise DomainError("invalid_rights")
    with tenant_context(business_id, actor.pk):
        # The firm's row first, as every firm change takes it (lock order: firm, then the business): a reinstatement
        # that changes the role waits for this assignment, then finds it among the memberships to follow.
        firm_admin_locked(actor, device)
        lock_audit_chain()
        _admin, staff = _assignable(actor, staff_id, business_id, device)
        role = "admin" if staff.role == "admin" else "staff"
        # The person's row before their devices are read, as activation locks it: a replacement that commits
        # first is in the list below; one that commits after waits, then carries this business over to its new device.
        Person.objects.select_for_update(no_key=True).filter(pk=staff.person_id).first()
        member = Membership.objects.filter(person=staff.person).first()
        if member and member.role not in OFFICE:
            raise DomainError("person_is_client_member", status=409)
        if seen is not None and seen != access_seen(member if member and member.active else None):
            raise DomainError("access_changed_meanwhile", ACCESS_CHANGED, 409)
        changed = bool(
            member and member.active
        )  # their rights here changed, rather than the client given to them
        had = set(member.rights) if changed else None
        member, _ = Membership.objects.update_or_create(
            person=staff.person, defaults={"role": role, "rights": sorted(set(rights)), "active": True}
        )
        devices = list(Device.objects.filter(person=staff.person, revoked_at__isnull=True))
        # The client's owner is told: access given,
        # or what they see changed; the same rights again are no change.
        from apps.notifications.security import recorded

        change = (
            "office_access_given" if had is None else "office_rights_changed" if set(rights) != had else None
        )
        recorded(
            "office.assigned",
            member.id,
            actor,
            change,
            staff.person,
            {"role": role, "rights": member.rights, "changed": changed, "devices": len(devices)},
        )
        token = None
        invitation = None
        if not devices and invite and not staff.person.agent:  # the assistant signs in nowhere: it has keys
            from apps.accounts.services import issue_invitation

            invitation, token = issue_invitation(actor, staff.person, role, sorted(set(rights)))
        from core.digest import member_changed, security_changed

        member_changed(staff.person_id, rights)  # their numbers here, with these rights (core/digest.py)
        if change:
            security_changed()  # and everyone's count of changes here, as the copy above may predate this one
    return member, invitation, token


def give_every_client(actor, staff_id, device=None, payroll=False):
    """Every member of staff handles every client: a
    new one is given each client the admin handles, with every right but payroll unless the administrator gives it
    (`payroll`), and one link, to the firm's own space first;
    the device it activates then serves them all, as every device serves its person. Unassigning a client stays
    possible. Returns (clients given, invitation, token)."""
    own = (
        FirmEvent.objects.filter(firm=firm_staff(actor, admin=True).firm, action="office.bootstrapped")
        .values_list("subject", flat=True)
        .first()
    )
    role = FirmStaff.objects.filter(id=staff_id).values_list("role", flat=True).first()
    rights = staff_rights(role, payroll)
    given, invitation, token = 0, None, None
    for business in sorted(office_businesses(actor), key=lambda b: str(b.id) != own):
        _member, issued, secret = assign_staff(
            actor, staff_id, business.id, rights, device, invite=invitation is None
        )
        invitation, token, given = invitation or issued, token or secret, given + (str(business.id) != own)
    return given, invitation, token


def unassign_staff(actor, staff_id, business_id, device=None):
    from apps.accounts.services import end_membership

    with tenant_context(business_id, actor.pk):
        lock_audit_chain()
        _admin, staff = _assignable(actor, staff_id, business_id, device)
        member = Membership.objects.filter(person=staff.person, active=True, role__in=OFFICE).first()
        if not member:
            raise Http404
        member.active = False
        member.save(update_fields=["active", "updated_at"])
        end_membership(member)  # their devices' access here ends with it
        from apps.notifications.security import recorded

        recorded(
            "office.unassigned", member.id, actor, "office_access_removed", staff.person
        )  # the owner is told
        from core.digest import refresh_after_change

        refresh_after_change()  # drops their numbers here (core/digest.py)
    return member


def name_order(name):
    """A name as people sort it, accents and case aside: the database sorts by code point, which put «Έψιλον» before
    «Δέλτα»."""
    import unicodedata

    return "".join(c for c in unicodedata.normalize("NFD", name) if not unicodedata.combining(c)).casefold()


def office_businesses(user):
    """Ids of businesses where this person currently has office access: their own membership directory only."""
    from core.tenancy import identity_context

    with identity_context(user.pk):
        ids = list(
            Membership.unscoped.filter(person=user, active=True, role__in=OFFICE).values_list(
                "business_id", flat=True
            )
        )
        businesses = sorted(
            Business.objects.filter(id__in=ids, active=True), key=lambda b: name_order(b.name)
        )
    staff = FirmStaff.objects.filter(person=user, active=True)
    firms = {s.firm_id for s in staff}
    return [b for b in businesses if b.firm_id in firms]


# --- Office alerts -------------------------------------------------------------------------------------------

STALL_AFTER = {"scan": timedelta(minutes=30), "dgx": timedelta(hours=2)}
RESEND_ATTEMPTS = 3
ALERT_ACTIONS = {
    "publication_stalled": {"retry", "resolve"},
    "publication_exception": {"resolve"},
    "publication_review": {"resolve"},
    "scan_unavailable": {"retry", "resolve"},
    "scan_stopped": {
        "resolve"
    },  # never scanned again (documents.scan_interrupted): the client sends a new copy
    "delivery_unknown": {"confirm_delivered", "resend", "abandon"},
    "delivery_undelivered": {"resend", "abandon"},
    "obligation_overdue": {"resolve"},
    "device_request": {"resolve"},
    "invitation_reused": {"resolve"},
    # archive_behind has no action: it closes by itself once the office archive holds every item (relay.sweep).
}


STALL_STAGE = {"scan_pending": "received", "dgx_pending": "awaiting_ai", "dgx_failed": "awaiting_ai"}
DELIVERY_ALERTS = {"delivery_unknown": "unknown", "delivery_undelivered": "undelivered"}
# Device requests, reused activation links and the relay's delivery alerts: any office member.
SUBJECT_RIGHTS = {
    "notification": {"messages"},
    "obligation": {"tasks"},
    "membership": set(),
    "invitation": set(),
    "device": set(),
    "business": set(),
}


def alert_rights(alert):
    """The client rights needed to see or act on an alert: its subject's own rights (a submission's report and file, a
    document's right). An alert shows nothing of its subject but a kind, a reason code and a time, so the rest of a
    page's rule (a file sent in a message to fewer people, a report's narration) is not repeated here. Unknown subjects
    need a right nobody has."""
    return alerts_rights([alert])[0]


def alerts_rights(alerts):
    """alert_rights for many alerts at once, one query per kind of subject: the office's counts read every open alert
    of a client (core/digest.py)."""
    from apps.publishing.models import Submission
    from apps.documents.models import Document
    from apps.obligations.models import Obligation

    wanted = {}
    for alert in alerts:
        wanted.setdefault(alert.subject_kind, set()).add(str(alert.subject_id))

    def rows(kind, model, *fields):
        """Only the rights, never the whole row (a file's holds its extracted text), keyed by the id as text: an
        alert just raised may hold its subject's id as text."""
        if kind not in wanted:
            return {}
        return {
            str(row[0]): row[1:]
            for row in model.objects.filter(id__in=wanted[kind]).values_list("id", *fields)
        }

    submissions = rows("submission", Submission, "deliverable__right", "document__right")
    documents = rows("document", Document, "right")
    obligations = rows("obligation", Obligation, "right")
    needed = []
    for alert in alerts:
        key = str(alert.subject_id)
        if alert.subject_kind == "submission":
            item = submissions.get(key)
            needed.append({item[0] or "reports", item[1] or "documents"} if item else {"reports"})
        elif alert.subject_kind == "document":
            needed.append({(documents.get(key) or [""])[0] or "documents"})
        elif (
            alert.subject_kind == "obligation"
        ):  # a ΦΜΥ or ΕΦΚΑ payment needs the payroll right too (rights_of)
            needed.append({"tasks", "payroll"} if obligations.get(key) == ("payroll",) else {"tasks"})
        else:
            needed.append(SUBJECT_RIGHTS.get(alert.subject_kind, {"-"}))
    return needed


def visible_alerts(member, alerts):
    rights, alerts = set(member.rights), list(alerts)
    return [alert for alert, needed in zip(alerts, alerts_rights(alerts)) if needed <= rights]


# A person's "resolve" on these is final while the subject stays as it was: the sweep must not raise the same
# alert again every five minutes.
FINAL_ON_RESOLVE = {"publication_exception", "obligation_overdue"}


def raise_alert(kind, subject_kind, subject_id, detail=""):
    """Call under the business write lock. At most one open alert per (kind, subject)."""
    if OfficeAlert.objects.filter(kind=kind, subject_id=subject_id, resolved_at__isnull=True).exists():
        return None
    # An overdue alert is final for that revision only: a reopened obligation that runs late again is new news.
    same = {"detail": detail[:120]} if kind == "obligation_overdue" else {}
    if (
        kind in FINAL_ON_RESOLVE
        and OfficeAlert.objects.filter(
            kind=kind, subject_id=subject_id, resolution="resolve", resolved_by__isnull=False, **same
        ).exists()
    ):
        return None
    alert = OfficeAlert.objects.create(
        kind=kind, subject_kind=subject_kind, subject_id=subject_id, detail=detail[:120]
    )
    record("alert.raised", alert.id, metadata={"kind": kind, "detail": detail[:120]}, actor_kind="automation")
    return alert


def _still_open(alert):
    from apps.publishing.models import Submission
    from apps.documents.models import Document
    from apps.notifications.models import Notification
    from apps.obligations.models import Obligation

    if alert.kind == "publication_stalled":
        # Open only while the submission is still in the stage the alert names: once it moves on, this alert
        # closes and the next stage gets its own (with its own clock and its own retry).
        return Submission.objects.filter(
            id=alert.subject_id, status=STALL_STAGE.get(alert.detail, "-")
        ).exists()
    if alert.kind == "publication_exception":
        return Submission.objects.filter(id=alert.subject_id, status="exception").exists()
    if alert.kind == "publication_review":
        return Submission.objects.filter(id=alert.subject_id, status="ready").exists()
    if alert.kind == "scan_unavailable":  # a file the scans stopped on has its own alert, scan_stopped
        return (
            Document.objects.filter(id=alert.subject_id, scan_state="quarantined")
            .exclude(scan_detail="scan_stopped")
            .exists()
        )
    if alert.kind == "scan_stopped":
        return Document.objects.filter(id=alert.subject_id, scan_state="quarantined").exists()
    if alert.kind in DELIVERY_ALERTS:
        return Notification.objects.filter(id=alert.subject_id, status=DELIVERY_ALERTS[alert.kind]).exists()
    if alert.kind == "obligation_overdue":
        return Obligation.objects.filter(id=alert.subject_id, status="open").exists()  # cancelled too ends it
    return True


def alert_subject_name(alert):
    """Which device or person a relay alert is about, for the office page only (never stored with the alert)."""
    from apps.accounts.models import Device

    if alert.subject_kind == "device":
        device = Device.objects.filter(id=alert.subject_id).select_related("person").first()
        return f"{device.person.email} · {device.label}" if device else ""
    if alert.subject_kind == "membership":
        member = Membership.objects.filter(id=alert.subject_id).select_related("person").first()
        return member.person.email if member else ""
    return ""


def scan_for_alerts(now=None):
    """Sweep step, under the business write lock: raise alerts for stuck work, close those that cleared."""
    from apps.publishing.models import Submission
    from apps.documents.models import Document
    from apps.notifications.models import Notification
    from apps.obligations.models import Obligation

    now = now or timezone.now()
    raised = []
    for alert in OfficeAlert.objects.filter(resolved_at__isnull=True):
        if not _still_open(alert):
            alert.resolved_at = now
            alert.resolution = "cleared"
            alert.save(update_fields=["resolved_at", "resolution", "updated_at"])
    from django.db.models import CharField, Exists, OuterRef, Value
    from django.db.models.functions import Cast, Concat

    for item in Submission.objects.filter(status="received", created_at__lt=now - STALL_AFTER["scan"]):
        raised.append(raise_alert("publication_stalled", "submission", item.id, "scan_pending"))
    for item in Submission.objects.filter(status="awaiting_ai", updated_at__lt=now - STALL_AFTER["dgx"]):
        raised.append(raise_alert("publication_stalled", "submission", item.id, "dgx_pending"))
    exc_alerts = OfficeAlert.objects.filter(kind="publication_exception", subject_id=OuterRef("id"))
    exc_handled = Exists(exc_alerts.filter(resolved_at__isnull=True)) | Exists(
        exc_alerts.filter(resolution="resolve", resolved_by__isnull=False)
    )
    for item in Submission.objects.filter(status="exception").exclude(exc_handled):
        raised.append(
            raise_alert(
                "publication_exception",
                "submission",
                item.id,
                ",".join(item.script_checks.get("errors", []))[:120] or "check_failed",
            )
        )
    # Measured from the upload, never from updated_at: every failed scan retry refreshes updated_at.
    for item in Document.objects.filter(
        scan_state="quarantined", created_at__lt=now - STALL_AFTER["scan"]
    ).exclude(scan_detail="scan_stopped"):
        raised.append(
            raise_alert("scan_unavailable", "document", item.id, item.scan_detail or "scan_pending")
        )
    for kind, status in DELIVERY_ALERTS.items():
        for item in Notification.objects.filter(status=status):
            raised.append(raise_alert(kind, "notification", item.id, item.channel))

    overdue = OfficeAlert.objects.filter(kind="obligation_overdue", subject_id=OuterRef("id"))
    told = Exists(overdue.filter(resolved_at__isnull=True)) | Exists(
        overdue.filter(
            resolution="resolve",
            resolved_by__isnull=False,
            detail=Concat(Value("r"), Cast(OuterRef("revision"), CharField())),
        )
    )
    for item in Obligation.objects.filter(due_at__lt=now, status="open").exclude(told):
        alert = raise_alert("obligation_overdue", "obligation", item.id, f"r{item.revision}")
        if alert:  # the client is not reminded after a deadline: the office is told, to call or write to them
            from apps.obligations.services import tell_office_lapsed

            tell_office_lapsed(item)
        raised.append(alert)
    return [a for a in raised if a]


def act_on_alert(user, alert_id, action, note=""):
    """An explicit, audited human decision. Call under the business write lock (endpoint)."""
    from core.policy import membership_for

    member = membership_for(user, office=True)
    alert = OfficeAlert.objects.select_for_update().filter(id=alert_id, resolved_at__isnull=True).first()
    if not alert or not alert_rights(alert) <= set(member.rights):
        raise Http404
    if action not in ALERT_ACTIONS.get(alert.kind, set()):
        raise DomainError("alert_action_not_allowed", status=409)
    note = text(note, 2000, "note_too_long")
    if action in {"resolve", "abandon", "confirm_delivered", "resend"} and not note.strip():
        raise DomainError("note_required", "Γράψτε σύντομα τι ελέγξατε.")
    if action == "retry":
        _retry(alert)
    elif alert.kind in DELIVERY_ALERTS:
        _decide_delivery(alert, action)
    alert.resolved_at = timezone.now()
    alert.resolved_by = user
    alert.resolution = action
    alert.note_enc = encrypt_text(note, "office-alert-note", alert.business_id, alert.id)
    alert.save(update_fields=["resolved_at", "resolved_by", "resolution", "note_enc", "updated_at"])
    record("alert." + action, alert.id, user, {"kind": alert.kind})
    return alert


def _retry(alert):
    """Retry what is stuck NOW (the subject's current state), never what the alert said when it was raised."""
    from core.queue import defer_reliably
    from apps.documents.tasks import scan_document
    from apps.publishing.models import Submission

    if alert.subject_kind == "document":
        defer_reliably(
            scan_document,
            lock=f"scan:{alert.subject_id}",
            business_id=str(alert.business_id),
            document_id=str(alert.subject_id),
        )
        return
    if alert.kind == "publication_stalled":
        submission = Submission.objects.select_for_update().get(id=alert.subject_id)
        if submission.status == "received":
            defer_reliably(
                scan_document,
                lock=f"scan:{submission.document_id}",
                business_id=str(alert.business_id),
                document_id=str(submission.document_id),
            )
            return
        if submission.status == "awaiting_ai":
            from apps.publishing.services import requeue_check

            requeue_check(submission)
            return
        raise DomainError("publication_check_stale", status=409)
    raise DomainError("alert_action_not_allowed", status=409)


def _decide_delivery(alert, action):
    """The provider may or may not have delivered. Only a person decides; a resend may duplicate the message."""
    from apps.notifications.models import Notification

    item = (
        Notification.objects.select_for_update()
        .filter(id=alert.subject_id, status=DELIVERY_ALERTS[alert.kind])
        .first()
    )
    if not item:
        raise DomainError("delivery_already_resolved", status=409)
    if action == "confirm_delivered":
        item.status = "delivered"
    elif action == "resend":
        # A NEW logical delivery (new generation: new idempotency key and Message-ID), so the provider
        # cannot fold it into the earlier one. A fresh, small attempt budget; numbering continues, nothing is reset.
        item.status = "queued"
        item.available_at = timezone.now()
        item.lease_hash = ""
        item.lease_until = None
        item.attempt_limit = item.attempt_count + RESEND_ATTEMPTS
        item.generation += 1
    else:
        item.status = "cancelled"
    item.save(
        update_fields=[
            "status",
            "available_at",
            "lease_hash",
            "lease_until",
            "attempt_limit",
            "generation",
            "updated_at",
        ]
    )
