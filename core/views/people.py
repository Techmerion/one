"""Workflow views: people."""

from apps.accounts.services import activation_url
from apps.audit.services import record
from apps.businesses.models import Business
from apps.businesses.models import BusinessSettings
from apps.businesses.models import Membership
from core.errors import DomainError
from core.http import endpoint
from core.policy import OFFICE
from core.validation import deep_link
from django.http import JsonResponse
from django.shortcuts import render
from django.utils import timezone
from ._shared import context, input_data, respond


@endpoint("people", right="people", owner=True)
def people(request, business_id):
    from apps.audit.history import access_history
    from apps.accounts.services import DEVICE_LIMIT, device_counts
    from core.office import access_state

    # The live devices of this business's own people. The office's devices are the office's to lock
    # (accounts.services.revoke_device).
    from apps.accounts.models import Device

    devices = (
        Device.objects.select_related("person")
        .filter(
            revoked_at__isnull=True,
            person__in=Membership.objects.filter(active=True).exclude(role__in=OFFICE).values("person"),
        )
        .order_by("created_at")
    )
    # Each person's devices against the limit of two, and the links not used yet (an invitation that lapsed is sent
    # again from here).
    members = list(Membership.objects.select_related("person").order_by("-active", "created_at"))
    counts = device_counts(m.person_id for m in members)
    from apps.businesses.services import access_seen

    for item in members:
        item.devices = counts.get(item.person_id, 0)
        item.seen = access_seen(item)  # what this row's rights form shows (membership_rights)
    # Before the links are read: what the invite form sends back as `seen`. A link made after this moment may not
    # be on the page.
    made = timezone.now().isoformat()
    _, pending, lapsed = access_state(business_id)
    flags, _ = BusinessSettings.objects.get_or_create()
    from apps.notifications.security import lines

    return render(
        request,
        "people.html",
        context(
            request,
            business_id,
            "people",
            members=members,
            devices=devices,
            pending=pending,
            lapsed=lapsed,
            page_made=made,
            device_limit=DEVICE_LIMIT,
            history=access_history(request.user, request.membership),
            separate=flags.separate_conversations,
            owner_missing=not any(m.active and m.role == "owner" for m in members),
            changes=lines(),
        ),
    )  # «Πρόσφατες αλλαγές»: who each security notice is about


def _invited(request, business, invitation, token, message):
    """After the invitation commits: the email with the link goes at once, and the office keeps the link as well. The
    business was read in the phase that made the link, so a freeze committed since cannot hide a link already made."""
    from apps.accounts.invitation_mail import email_invitation

    email = email_invitation(invitation, token, business, request.user)
    return JsonResponse(
        {
            "invitation_id": str(invitation.id),
            "activation_url": activation_url(invitation, token),
            "email": email,
            "message": message + " " + email["message"],
            # What the invite form shows from now on: the page stays open, and its next link is given knowing this one.
            "seen": invitation.created_at.isoformat(),
        },
        status=201,
    )


@endpoint("invite", methods=("POST",), right="people", owner=True, phased=True)
def invite_view(request, business_id):
    from apps.accounts.services import invite, limit, page_moment

    # Count rejected identities as well as successful invitations, outside the tenant transaction that may roll back.
    # The caller key spans businesses/devices; another caller's onboarding has its own allowance.
    limit(
        f"invitation-person:{request.user.pk}",
        maximum=200 if request.membership.role in OFFICE else 30,
        seconds=3600,
        request=request,
        ids={"person": request.user.pk},
    )
    data = input_data(request)
    rights = data.get("rights", [])
    if isinstance(rights, str):
        rights = [r.strip() for r in rights.split(",") if r.strip()]
    with request.tenant(lock=True):
        invitation, token = invite(
            request.user,
            data["email"],
            data.get("role", "helper"),
            rights,
            seen=page_moment(data.get("seen")),
        )
        business = Business.objects.get(id=business_id)
    return _invited(request, business, invitation, token, "Η πρόσκληση δημιουργήθηκε.")


@endpoint("invitation_renew", methods=("POST",), right="people", owner=True, phased=True)
def invitation_renew(request, business_id, object_id):
    """A new link for someone who never activated (the link lapsed, or the email never arrived): the old one stops."""
    from apps.accounts.services import renew_invitation, limit

    limit(
        f"invitation-person:{request.user.pk}",
        maximum=200 if request.membership.role in OFFICE else 30,
        seconds=3600,
        request=request,
        ids={"person": request.user.pk},
    )
    with request.tenant(lock=True):
        invitation, token = renew_invitation(request.user, object_id)
        business = Business.objects.get(id=business_id)
    return _invited(request, business, invitation, token, "Νέα πρόσκληση· η προηγούμενη δεν ισχύει πια.")


@endpoint("revoke_device", methods=("POST",), phased=True)
def revoke_device(request, business_id, object_id):
    """«Κλείδωμα»: a device of this business's people, from «Άνθρωποι & συσκευές», or one of the person's own, from
    «Οι συσκευές σας» (accounts.services.revoke_device says who may)."""
    from apps.accounts.services import recorded_elsewhere, revoke_device as revoke

    with request.tenant(lock=True):
        everywhere = revoke(request.user, object_id)
    if everywhere:  # locked everywhere: the person's other clients, each in its own space after this commits
        recorded_elsewhere(
            everywhere, own=everywhere.person_id == request.user.pk
        )  # a restart: the sweep (Device.unrecorded)
    # The page again, without the locked device's row; the device in
    # hand locked has nowhere left here.
    own = str(getattr(getattr(request, "device", None), "id", "")) == str(object_id)
    from core.policy import opens_people

    back = "people/" if opens_people(request.membership) else "notifications/#my-devices"
    return respond(
        request,
        {"revoked": True},
        "/" if own else deep_link(business_id, back),
        message="Η συσκευή κλειδώθηκε.",
    )


@endpoint("membership_rights", methods=("POST",), owner=True, right="people")
def membership_rights(request, business_id, object_id):
    from apps.businesses.services import ACCESS_CHANGED, access_seen

    data = input_data(request)
    member = Membership.objects.select_for_update().get(id=object_id)
    # The page's form sends every box as its page showed it. Under the row's lock: one that saw another role, state
    # or rights changes nothing. A call that sends no `seen` is taken as before.
    if isinstance(data.get("seen"), str) and data["seen"] != access_seen(member):
        raise DomainError("access_changed_meanwhile", ACCESS_CHANGED, 409)
    office_admin = request.membership.role == "admin"
    # An owner's access is the office administrator's: corrected here, or ended when they leave or sell the business,
    # their other businesses staying theirs.
    if member.role in OFFICE or (member.role == "owner" and not office_admin):
        raise DomainError("protected_membership", status=403)
    appoint = data.get("owner") in (True, "true")
    if appoint:
        # A member who takes the business over becomes its owner here, while it has none: their devices are theirs
        # already, and a link could never change their membership.
        if (
            not office_admin
            or not member.active
            or Membership.objects.filter(role="owner", active=True).exists()
        ):
            raise DomainError("protected_membership", status=403)
        member.role = "owner"
        rights = sorted(request.membership.rights)
    else:
        rights = data.get("rights", [])
        if isinstance(rights, str):
            rights = [x for x in rights.split(",") if x]
        if not set(rights) <= set(request.membership.rights):
            raise DomainError("cannot_grant_unheld_rights", status=403)
    had = set(member.rights) if member.active else None
    member.rights = rights
    if data.get("revoke") in (True, "true"):
        member.active = False
    member.save()
    # The owner and the person are told of a real change (notifications/security.py); the same rights again are none.
    from apps.notifications.security import recorded

    change = (
        None
        if had is None
        else "person_removed"
        if not member.active
        else "rights_changed"
        if appoint or set(rights) != had
        else None
    )
    recorded(
        "membership.updated",
        member.id,
        request.user,
        change,
        member.person,
        {"rights": sorted(rights), "active": member.active, "role": member.role},
    )
    if not member.active:
        from apps.accounts.services import end_membership

        end_membership(member)
    return JsonResponse(
        {"saved": True, "redirect": deep_link(business_id, "people/")}
    )  # the page shows the new rights


@endpoint("conversations", methods=("POST",), owner=True, right="people")
def conversations(request, business_id):
    """The owner's choice: one conversation with the office that every owner and representative
    reads, or each their own. Helpers and employees read only their own either way."""
    data = input_data(request)
    value = data.get("separate")
    value = (
        value[-1] if isinstance(value, list) and value else value
    )  # a hidden "false", then "true" when ticked
    flags, _ = BusinessSettings.objects.select_for_update().get_or_create()
    flags.separate_conversations = value in (True, "true", "1", "on")
    flags.save(update_fields=["separate_conversations", "updated_at"])
    record("conversations.changed", flags.id, request.user, {"separate": flags.separate_conversations})
    return respond(
        request,
        {"saved": True, "separate": flags.separate_conversations},
        deep_link(business_id, "people/"),
        message="Αποθηκεύτηκε: κάθε πρόσωπο έχει δική του συνομιλία με το γραφείο."
        if flags.separate_conversations
        else "Αποθηκεύτηκε: ιδιοκτήτες και εκπρόσωποι βλέπουν όλη τη συνομιλία με το γραφείο.",
    )
