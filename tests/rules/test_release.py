"""What a read built leaves only if the device, the key, the membership and the rights it was
built with still hold. A revocation through another business, or by the firm, takes another lock than this client's
chain and could commit while the answer was put together; a right removed meanwhile narrowed what it may hold."""

from django.utils import timezone
from apps.accounts.models import Device
from apps.businesses.models import FirmStaff, Membership, OfficeKey
from apps.documents import services as documents
from apps.messaging import services as messaging
from core import office as office_pages
from core.tenancy import tenant_context
from tests.rules.test_office_api import api, assistant, key
from tests.support.acts import post, send
from tests.support.ceremony import JSON
from tests.support.content import report
from tests.support.world import AFM


def test_a_client_read_does_not_leave_once_its_device_is_locked_or_a_right_is_removed(cast, monkeypatch):
    send(cast, "owner_a", "SYNTHETIC words the poll must not carry")
    rows = messaging.message_rows

    def revoking(user, member, **how):  # as the poll asks for them
        Device.objects.filter(id=cast.devices["owner_a"].id).update(
            revoked_at=timezone.now()
        )  # from another business
        return rows(user, member, **how)

    monkeypatch.setattr(messaging, "message_rows", revoking)
    refused = cast.client("owner_a").get(cast.page(cast.A, "api/messages/"), headers=JSON)
    assert refused.status_code == 401 and b"SYNTHETIC words" not in refused.content
    Device.objects.filter(id=cast.devices["owner_a"].id).update(revoked_at=None)

    def narrowing(user, member, **how):
        with tenant_context(cast.A.id):
            Membership.objects.filter(id=member.id).update(rights=sorted(member.rights)[1:])
        return rows(user, member, **how)

    monkeypatch.setattr(messaging, "message_rows", narrowing)
    narrowed = cast.client("owner_a").get(cast.page(cast.A, "api/messages/"), headers=JSON)
    assert (narrowed.status_code, narrowed.json()["error"]) == (403, "access_changed")
    monkeypatch.setattr(messaging, "message_rows", rows)
    assert cast.client("owner_a").get(cast.page(cast.A, "api/messages/"), headers=JSON).status_code == 200


def test_a_zip_does_not_leave_once_the_device_is_locked_during_its_last_checks(cast, monkeypatch):
    """The ZIP is a POST that reads: its release gate checked the device on entry only."""
    version = report(cast.A, title="SYNTHETIC folder report")
    released = documents.bank_pack_release

    def revoking(user, items):
        released(user, items)
        Device.objects.filter(id=cast.devices["owner_a"].id).update(revoked_at=timezone.now())

    monkeypatch.setattr(documents, "bank_pack_release", revoking)
    refused = post(cast, "owner_a", "documents/bank-pack/", {"ids": [str(version.document_id)]})
    assert refused.status_code == 401 and not refused.content.startswith(b"PK")


def test_an_office_page_does_not_leave_once_its_staff_member_is_deactivated(cast, monkeypatch):
    rows = office_pages.client_rows

    def deactivating(user, handled, own):
        FirmStaff.objects.filter(person=user).update(active=False)
        return rows(user, handled, own)

    monkeypatch.setattr(office_pages, "client_rows", deactivating)
    refused = cast.client("admin").get("/office/", headers=JSON)
    assert refused.status_code == 403 and b"clients" not in refused.content


def test_an_api_read_does_not_leave_with_rights_removed_or_a_key_revoked_meanwhile(cast, monkeypatch):
    item, secret = key(cast, ["clients:read"])
    summary = office_pages.client_summary

    def narrowing(user, member, business, **kw):
        with tenant_context(business.id):
            Membership.objects.filter(id=member.id).update(rights=sorted(member.rights)[1:])
        return summary(user, member, business, **kw)

    monkeypatch.setattr(office_pages, "client_summary", narrowing)
    narrowed = api(secret).get(f"/api/office/clients/{AFM['A']}/")
    assert (narrowed.status_code, narrowed.json()["error"]) == (403, "access_changed")
    monkeypatch.setattr(office_pages, "client_summary", summary)
    assert api(secret).get(f"/api/office/clients/{AFM['A']}/").status_code == 200
    from apps.businesses import assistant as agent

    authenticate = agent.authenticate

    def revoking(request, scope):
        found = authenticate(request, scope)
        OfficeKey.objects.filter(id=item.id).update(revoked_at=timezone.now())
        return found

    monkeypatch.setattr(agent, "authenticate", revoking)
    refused = api(secret).get("/api/office/")
    assert refused.status_code == 401 and b"SYNTHETIC automation" not in refused.content
    assert assistant(cast).person.agent


def test_the_business_chooser_does_not_list_a_business_this_device_lost_meanwhile(cast, monkeypatch):
    """The chooser read the businesses once; access removed while it was put together still sent the name
    and ΑΦΜ. It is read again before it leaves, and a changed list is shown as it is now."""
    from apps.businesses.models import Membership
    from core import views
    from tests.support import world

    world.member(cast.B, cast.owner_a, "representative", world.NO_PAYROLL)
    real = views.render

    def removing(request, template, *args, **kw):
        if template == "business_list.html":
            with tenant_context(cast.B.id):
                Membership.objects.filter(person=cast.owner_a).update(active=False)
        return real(request, template, *args, **kw)

    monkeypatch.setattr(views, "render", removing)
    changed = cast.client("owner_a").get("/")
    assert (
        changed.status_code == 302
        and changed["Location"] == "/"
        and cast.B.afm.encode() not in changed.content
    )


def test_a_report_withdrawn_while_its_page_waited_for_the_lock_is_not_shown(cast, monkeypatch):
    """The page read the version, then waited for the lock behind the withdrawal, and showed the summary of
    the version it had read. The lock is now taken before the version is read."""
    from apps.audit import services as audit
    from apps.publishing.models import Version
    from core import views

    version = report(cast.A, title="SYNTHETIC withdrawn meanwhile", summary="SYNTHETIC summary words")
    real = audit.lock_audit_chain

    def withdrawn_first():  # the withdrawal held the lock and committed while the page waited
        Version.objects.filter(id=version.id).update(status="withdrawn", withdrawn_at=timezone.now())
        real()

    monkeypatch.setattr(views, "lock_audit_chain", withdrawn_first)
    shown = cast.client("owner_a").get(cast.page(cast.A, f"numbers/{version.id}/"))
    assert shown.status_code == 404 and b"SYNTHETIC summary words" not in shown.content


def test_an_office_list_of_clients_does_not_leave_once_a_client_was_removed_from_it(cast, monkeypatch):
    """The office's start page and the API's list of clients checked the person and the key before they
    left, not the clients: one unassigned meanwhile still left in the list."""
    from apps.businesses.models import Membership

    rows = office_pages.client_rows

    def removing(user, handled, own):
        with tenant_context(cast.B.id):
            Membership.objects.filter(person=cast.admin).update(active=False)
        return rows(user, handled, own)

    monkeypatch.setattr(office_pages, "client_rows", removing)
    refused = cast.client("admin").get("/office/", headers=JSON)
    assert (refused.status_code, refused.json()["error"]) == (403, "access_changed")
    monkeypatch.undo()
    with tenant_context(cast.B.id):  # the admin handles B again, so the assistant is given it too
        Membership.objects.filter(person=cast.admin).update(active=True)
    _item, secret = key(cast, ["clients:read"])
    agent = assistant(cast).person

    def narrowing(user, handled, own):
        with tenant_context(cast.B.id):
            Membership.objects.filter(person=agent).update(rights=["messages"])
        return rows(user, handled, own)

    monkeypatch.setattr(office_pages, "client_rows", narrowing)
    narrowed = api(secret).get("/api/office/clients/")
    assert (narrowed.status_code, narrowed.json()["error"]) == (403, "access_changed")


def test_a_firm_page_does_not_leave_once_its_reader_is_staff_elsewhere_or_lost_the_admin_role(
    cast, monkeypatch
):
    """The check before a firm page left asked only whether the person was staff (an administrator) anywhere:
    moved to another firm, or no longer an administrator, they still got the page built for the first."""
    page = office_pages._firm_page

    def demoting(request, *args, **kw):
        FirmStaff.objects.filter(person=request.user).update(role="clerk")
        return page(request, *args, **kw)

    monkeypatch.setattr(office_pages, "_firm_page", demoting)
    refused = cast.client("admin").get("/office/settings/", headers=JSON)
    assert (refused.status_code, refused.json()["error"]) == (403, "access_changed")
