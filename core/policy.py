from django.http import Http404
from apps.businesses.models import Business, Membership, BusinessSettings
from .tenancy import current_scope
from .errors import DomainError

RIGHTS = {
    "reports",
    "documents",
    "payroll",
    "messages",
    "tasks",
    "updates",
    "decisions",
    "approvals",
    "people",
}
OFFICE = {"staff", "admin"}


def staff_rights(role, payroll=False):
    """The rights a member of staff is given at a client by default. Payroll is opt-in: an administrator, who grants
    access, holds every right; anyone else gets payroll only where an administrator gives it to them."""
    return sorted(RIGHTS if role == "admin" or payroll else RIGHTS - {"payroll"})


def office_capability(user, firm_id, admin=False):
    """Office access comes from active staff status in the business's own firm, re-read on every request (so a
    deactivation takes effect everywhere at once), never from Person.is_staff or a membership role alone."""
    from apps.businesses.models import FirmStaff

    staff = FirmStaff.objects.filter(firm_id=firm_id, person=user, active=True).first()
    return bool(staff) and (staff.role == "admin" or not admin)


OWNERS = {"owner", "admin"}  # the client's owner, and the office's administrators, at that client


def opens_people(membership):
    """Whether this membership opens «Άνθρωποι & συσκευές» (the people page's own rule: owner=True, right="people"),
    so whatever shows a part of that page elsewhere follows the same rule."""
    return membership.role in OWNERS and "people" in membership.rights


def membership_for(user, right=None, office=False, owner=False):
    scope = current_scope()
    business = Business.objects.filter(id=scope.business_id, active=True).first()
    membership = Membership.objects.filter(person=user, active=True, person__is_active=True).first()
    if not business or not membership:
        raise Http404
    if membership.role in OFFICE and not office_capability(
        user, business.firm_id, admin=membership.role == "admin"
    ):
        # An office membership without current firm staff status opens nothing, not even client-level pages.
        raise Http404
    if office and membership.role not in OFFICE:
        raise DomainError("office_required", status=403)
    if owner and membership.role not in OWNERS:
        raise DomainError("owner_required", status=403)
    if right and right not in membership.rights:
        raise Http404
    return membership


def still_holds(before, after):
    """A read's last check, before what it built leaves: the membership found again must still hold
    the role and every right the answer was built with; a right removed meanwhile withholds it. So does a switch to
    separate conversations made while the answer was built under one shared conversation: a message
    meant for another person may be in it."""
    if after.role != before.role or not set(before.rights) <= set(after.rights):
        raise DomainError("access_changed", "Η πρόσβασή σας άλλαξε. Ανοίξτε ξανά τη σελίδα.", 403)
    if getattr(before, "_separate", None) is False:
        from apps.messaging.services import separate

        if separate(after):
            raise DomainError("access_changed", "Η πρόσβασή σας άλλαξε. Ανοίξτε ξανά τη σελίδα.", 403)
    return after


def check_write():
    flags, _ = BusinessSettings.objects.get_or_create()
    if flags.read_only:
        raise DomainError("read_only", "Ο χώρος λειτουργεί προσωρινά μόνο για ανάγνωση.", 423)
    return flags


def check_download():
    flags, _ = BusinessSettings.objects.get_or_create()
    if flags.downloads_paused:
        raise DomainError("downloads_paused", status=423)
