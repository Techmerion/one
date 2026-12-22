"""TENANT-01..05: one client's data never reaches another client, through SQL, the request path or a service key."""

import uuid
import pytest
from django.db import connection, transaction, ProgrammingError
from django.http import Http404
from core.errors import DomainError, MissingTenant
from core.tenancy import tenant_context, identity_context
from apps.businesses.models import Business, Membership, FirmStaff
from apps.documents.models import Document
from apps.documents.storage import stage_bytes
from tests.support import world
from tests.support.routes import PERSON_ROUTES, SERVICE_ROUTES, fill, handler_spy, method, service_token, view

JSON = {"accept": "application/json"}


def stored_document(business, name="note.txt", raw=b"synthetic text", **fields):
    staged = stage_bytes(raw, name, business.id)
    with tenant_context(business.id):
        doc = Document(
            id=staged.document_id,
            name=staged.name,
            mime=staged.mime,
            sha256=staged.sha256,
            size=staged.size,
            storage_key=staged.storage_key,
            scan_state="clean",
            **fields,
        )
        doc.save(force_insert=True)
    return doc


def count(sql, params=()):
    with connection.cursor() as cursor:
        cursor.execute(sql, params)
        return cursor.fetchone()[0]


def sql_in(business_id, sql, params=()):
    """Raw SQL inside a tenant scope, in its own savepoint so a refusal leaves the transaction usable."""
    with tenant_context(business_id):
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(sql, params)
            return cursor.rowcount


# TENANT-01: forced RLS under the runtime role -------------------------------------------------------------------


def test_without_a_tenant_no_client_row_is_visible_to_sql(cast):
    stored_document(cast.A)
    stored_document(cast.B)
    assert count("SELECT count(*) FROM documents_document") == 0
    assert count("SELECT count(*) FROM businesses_membership") == 0
    assert count("SELECT count(*) FROM businesses_business") == 0


TENANT = "(business_id = (NULLIF(current_setting('app.business_id'::text, true), ''::text))::uuid)"


def test_every_client_table_has_exactly_the_tenant_policies_and_no_wider_one(db):
    """The SQL witnesses above read a few tables; the ORM adds its own filter on every other, so a policy
    loosened there (USING (true), or one more permissive policy, which PostgreSQL ORs in) went unseen. Every policy on
    every client table is pinned here; the few that differ are named."""
    import json
    from pathlib import Path
    from django.conf import settings

    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT tablename, policyname, cmd, roles, permissive, qual, with_check FROM pg_policies "
            "WHERE schemaname = 'public'"
        )
        found = {
            (t, n): (cmd, sorted(roles), p, " ".join((q or "").split()), " ".join((w or "").split()))
            for t, n, cmd, roles, p, q, w in cursor.fetchall()
        }
    scoped = json.loads((Path(settings.BASE_DIR) / "docs/SCOPED_TABLES.json").read_text())
    usual = {
        "tenant_read": ("SELECT", TENANT, ""),
        "tenant_insert": ("INSERT", "", TENANT),
        "tenant_update": ("UPDATE", TENANT, TENANT),
        "tenant_delete": ("DELETE", TENANT, ""),
    }
    for table in scoped:
        if table == "businesses_business":
            continue
        for name, (cmd, qual, check) in usual.items():
            got = found.pop((table, name), None)
            if (table, name) == (
                "businesses_membership",
                "tenant_read",
            ):  # a person reads their own memberships
                own = "(person_id = (NULLIF(current_setting('app.actor_id'::text, true), ''::text))::bigint)"
                assert got == ("SELECT", ["public"], "PERMISSIVE", f"({TENANT} OR {own})", ""), got
                continue
            assert got == (cmd, ["public"], "PERMISSIVE", qual, check), (table, name, got)
    for table in (
        "businesses_officedigest",
        "notifications_notification",
    ):  # one's own rows, outside any client
        own = found.pop((table, "own_read"))
        assert own[0] == "SELECT" and own[3].startswith(
            "((NULLIF(current_setting('app.business_id'::text, true), ''::text) IS NULL) AND"
        ), own
    assert found.pop(("businesses_business", "directory_owner")) == (
        "SELECT",
        ["techmerion_owner"],
        "PERMISSIVE",
        "true",
        "",
    )
    # The Business table's own two, whole.
    this = "(id = (NULLIF(current_setting('app.business_id'::text, true), ''::text))::uuid)"
    member = (
        "(EXISTS ( SELECT 1 FROM businesses_membership m WHERE ((m.business_id = businesses_business.id) AND "
        "(m.person_id = (NULLIF(current_setting('app.actor_id'::text, true), ''::text))::bigint) AND m.active)))"
    )
    assert found.pop(("businesses_business", "business_select")) == (
        "SELECT",
        ["public"],
        "PERMISSIVE",
        f"({this} OR {member})",
        "",
    )
    assert found.pop(("businesses_business", "business_write")) == (
        "ALL",
        ["public"],
        "PERMISSIVE",
        this,
        this,
    )
    assert not found


def test_inside_a_tenant_sql_sees_that_tenant_only(cast):
    a = stored_document(cast.A)
    stored_document(cast.B)
    with tenant_context(cast.A.id):
        assert count("SELECT count(*) FROM documents_document") == 1
        assert count("SELECT count(*) FROM documents_document WHERE id = %s", [a.id]) == 1
        assert count("SELECT count(DISTINCT business_id) FROM businesses_membership") == 1
        assert count("SELECT count(*) FROM businesses_business") == 1


def test_a_tenant_cannot_write_or_change_another_tenants_rows(cast):
    b = stored_document(cast.B)
    assert sql_in(cast.A.id, "UPDATE documents_document SET name = 'x' WHERE id = %s", [b.id]) == 0
    assert sql_in(cast.A.id, "DELETE FROM documents_document WHERE id = %s", [b.id]) == 0
    with pytest.raises(ProgrammingError, match="row-level security"):
        sql_in(
            cast.A.id,
            "INSERT INTO messaging_conversation (id, business_id, created_at, updated_at) "
            "VALUES (%s, %s, now(), now())",
            [uuid.uuid4(), cast.B.id],
        )
    with tenant_context(cast.B.id):
        assert Document.objects.get(id=b.id).name == "note.txt"


def test_moving_a_row_to_another_tenant_is_refused_by_the_database(cast):
    a = stored_document(cast.A)
    with pytest.raises(ProgrammingError, match="row-level security"):
        sql_in(cast.A.id, "UPDATE documents_document SET business_id = %s WHERE id = %s", [cast.B.id, a.id])


def test_a_database_error_inside_a_tenant_scope_keeps_its_type(cast):
    with pytest.raises(ProgrammingError, match="row-level security"):
        with tenant_context(cast.A.id), connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO messaging_conversation (id, business_id, created_at, updated_at) "
                "VALUES (%s, %s, now(), now())",
                [uuid.uuid4(), cast.B.id],
            )


def test_the_orm_refuses_cross_tenant_writes_and_reads_without_a_tenant(cast):
    a = stored_document(cast.A)
    with tenant_context(cast.B.id):
        a.name = "moved"
        with pytest.raises(DomainError) as refused:
            a.save()
        assert refused.value.code == "cross_tenant_write"
    with pytest.raises(MissingTenant):
        list(Membership.objects.all())


def test_tenant_scopes_never_nest_across_businesses(cast):
    with tenant_context(cast.A.id):
        with pytest.raises(DomainError) as refused:
            with tenant_context(cast.B.id):
                pass
        assert refused.value.code == "cross_tenant_nested_transaction"
        with tenant_context(cast.A.id):  # the same business nests
            assert Membership.objects.filter(person=cast.owner_a).exists()
        with pytest.raises(DomainError):
            with identity_context(cast.owner_a.pk):
                pass


def test_the_tenant_setting_is_cleared_when_the_scope_ends(cast):
    with tenant_context(cast.A.id):
        pass
    assert count("SELECT count(*) FROM businesses_membership") == 0
    with connection.cursor() as cursor:
        cursor.execute("SELECT current_setting('app.business_id', true)")
        assert cursor.fetchone()[0] in ("", None)


def test_the_identity_scope_lists_only_the_persons_own_businesses(cast):
    with identity_context(cast.owner_a.pk):
        assert set(Business.objects.values_list("id", flat=True)) == {cast.A.id}
        assert set(Membership.unscoped.values_list("business_id", flat=True)) == {cast.A.id}
    with identity_context(cast.admin.pk):
        assert set(Business.objects.values_list("id", flat=True)) == {cast.A.id, cast.B.id}


def test_an_inactive_membership_does_not_list_its_business(cast):
    with tenant_context(cast.A.id):
        Membership.objects.filter(person=cast.rep).update(active=False)
    with identity_context(cast.rep.pk):
        assert not Business.objects.exists()


# TENANT-02: authority before business code ----------------------------------------------------------------------


def test_every_business_route_is_registered_with_its_authority():
    from core.http import ENDPOINTS
    import core.views  # noqa: F401  (registers the endpoints)

    for _route, name in PERSON_ROUTES:
        assert ENDPOINTS[name]["scope"] == "business", name
    for _route, name in SERVICE_ROUTES:
        assert ENDPOINTS[name]["scope"] == "service", name


@pytest.mark.parametrize("route,name", PERSON_ROUTES, ids=[n for _r, n in PERSON_ROUTES])
def test_a_person_of_another_business_never_reaches_a_handler(cast, route, name):
    client = cast.client("owner_b")
    with handler_spy(view(name)) as calls:
        response = client.generic(method(name), cast.page(cast.A, fill(route)), headers=JSON)
    assert response.status_code == 404, (name, response.status_code, response.content[:200])
    assert calls == []


def test_no_route_answers_a_value_of_the_wrong_type_with_a_server_error(cast, monkeypatch):
    """Each field a view reads, as a list on its own and as an object among plain words: a refusal, never a crash (an
    AttributeError escaped the endpoints as a 500). The fields are learnt from the views themselves, and real objects
    stand where a route names one, so a view gets past its lookup. The office's own forms are walked too, and the list
    and the object hold an "@": an address check reads only that far before it treats the value as text."""
    import core.http
    import core.office
    import core.views
    from tests.support.acts import send
    from tests.support.content import report

    read = set()

    class Watched(dict):
        def get(self, key, default=None):
            read.add(key)
            return super().get(key, default)

        def __getitem__(self, key):
            read.add(key)
            return super().__getitem__(key)

        def __contains__(self, key):
            read.add(key)
            return super().__contains__(key)

    for module in (core.views, core.office):
        monkeypatch.setattr(module, "input_data", lambda request: Watched(core.http.input_data(request)))
    real = {
        "office/versions/": report(cast.A).id,
        "office/messages/": send(cast, "owner_a"),
        "messages/": send(cast, "owner_a", "SYNTHETIC second"),
        "people/": cast.members[("rep", "A")].id,
    }
    paths = []
    for route, name in PERSON_ROUTES:
        if method(name) != "POST":
            continue
        prefix = next((p for p in real if route.startswith(p) and "<uuid:object_id>" in route), None)
        paths.append(
            (
                name,
                cast.page(
                    cast.A, fill(route.replace("<uuid:object_id>", str(real[prefix])) if prefix else route)
                ),
            )
        )
    clerk = FirmStaff.objects.get(person=cast.clerk).id
    paths += [
        (path, path)
        for path in (
            "/office/clients/",
            "/office/staff/",
            f"/office/staff/{clerk}/reinstate/",
            "/office/assignments/",
            "/office/send/",
        )
    ]
    crashed = []
    for name, path in paths:
        read.clear()
        tried, attempts = set(), [{}]
        while attempts:
            data = attempts.pop()
            try:
                response = cast.client("admin").post(
                    path, data, content_type="application/json", headers=JSON
                )
                if response.status_code >= 500:
                    crashed.append((name, data, response.status_code))
            except Exception as error:  # the test client raises what the view raised
                crashed.append((name, data, f"{type(error).__name__}: {error}"))
            for key in sorted(read - tried):
                tried.add(key)
                attempts += [
                    {key: ["SYNTHETIC", "@"]},
                    {**{k: "SYNTHETIC" for k in read}, key: {"SYNTHETIC": 1, "@": 1}},
                ]
    assert crashed == [], "; ".join(map(str, crashed))


def test_the_handler_spy_sees_an_authorized_call(cast):
    with handler_spy(view("today")) as calls:
        assert cast.client("owner_a").get(cast.page(cast.A), headers=JSON).status_code == 200
    assert len(calls) == 1


@pytest.mark.parametrize("route,name", SERVICE_ROUTES, ids=[n for _r, n in SERVICE_ROUTES])
def test_a_person_session_never_opens_a_service_route(cast, route, name):
    client = cast.client("admin", ip="127.0.0.1")
    response = client.generic(method(name), cast.page(cast.A, fill(route)), headers=JSON)
    assert response.status_code == 401
    assert response.json()["error"] == "service_auth_required"


@pytest.mark.parametrize("route,name", SERVICE_ROUTES, ids=[n for _r, n in SERVICE_ROUTES])
def test_a_service_key_for_one_business_never_opens_another(cast, route, name):
    from django.test import Client

    token = service_token(cast, name)
    client = Client(REMOTE_ADDR="127.0.0.1")
    response = client.generic(
        method(name), cast.page(cast.B, fill(route)), headers=world.worker_headers(token)
    )
    assert response.status_code == 404


def test_a_service_key_needs_its_scope(cast):
    from django.test import Client

    client = Client(REMOTE_ADDR="127.0.0.1")
    response = client.post(
        cast.page(cast.A, "internal/jobs/claim/"), headers=world.worker_headers(cast.publisher_token)
    )
    assert response.status_code == 401
    response = client.post(cast.page(cast.A, "api/import/"), headers=world.worker_headers(cast.worker_token))
    assert response.status_code == 401


def test_an_expired_or_revoked_service_key_opens_nothing(cast):
    from datetime import timedelta
    from django.test import Client
    from django.utils import timezone
    from apps.accounts.models import ServiceCredential

    client = Client(REMOTE_ADDR="127.0.0.1")
    ServiceCredential.objects.filter(id=cast.worker.id).update(
        expires_at=timezone.now() - timedelta(seconds=1)
    )
    assert (
        client.post(
            cast.page(cast.A, "internal/jobs/claim/"), headers=world.worker_headers(cast.worker_token)
        ).status_code
        == 401
    )
    ServiceCredential.objects.filter(id=cast.worker.id).update(
        expires_at=timezone.now() + timedelta(hours=1), revoked_at=timezone.now()
    )
    assert (
        client.post(
            cast.page(cast.A, "internal/jobs/claim/"), headers=world.worker_headers(cast.worker_token)
        ).status_code
        == 401
    )


# TENANT-03: office access needs current firm authority and the assignment ---------------------------------------


def test_is_staff_alone_opens_no_client(cast):
    who = world.person("impostor")
    who.is_staff = who.is_superuser = True
    who.save()
    dev, key = world.device(who)
    world.member(cast.A, who, "admin", world.ALL)
    client = world.browser(who, dev, key)
    assert client.get(cast.page(cast.A), headers=JSON).status_code == 404
    assert client.get(cast.page(cast.A, "office/inbox/"), headers=JSON).status_code == 404
    assert client.get("/office/", headers=JSON).status_code == 403


def test_a_clerk_reaches_only_assigned_clients(cast):
    client = cast.client("clerk")
    assert client.get(cast.page(cast.A), headers=JSON).status_code == 200
    assert client.get(cast.page(cast.B), headers=JSON).status_code == 404
    assert client.get(cast.page(cast.B, "office/inbox/"), headers=JSON).status_code == 404


def test_an_office_member_of_another_firm_opens_nothing_here(cast):
    world.member(cast.A, cast.admin2, "admin", world.ALL)
    client = cast.client("admin2")
    assert client.get(cast.page(cast.A), headers=JSON).status_code == 404
    assert client.get(cast.page(cast.A, "office/admin/"), headers=JSON).status_code == 404


def test_deactivated_staff_lose_every_page_of_every_client_at_once(cast):
    FirmStaff.objects.filter(person=cast.clerk).update(active=False)
    client = cast.client("clerk")
    for path in ["", "documents/", "messages/", "office/inbox/"]:
        assert client.get(cast.page(cast.A, path), headers=JSON).status_code == 404, path
    assert client.get("/office/", headers=JSON).status_code == 403


def test_a_demoted_administrators_admin_memberships_open_nothing(cast):
    FirmStaff.objects.filter(person=cast.admin).update(role="staff")
    client = cast.client("admin")
    assert (
        client.get(cast.page(cast.A), headers=JSON).status_code == 404
    )  # an admin membership needs the firm role
    assert client.post("/office/staff/", {"email": "x@example.test"}, headers=JSON).status_code == 403


def test_an_administrator_cannot_manage_another_firms_staff(cast):
    other = FirmStaff.objects.get(person=cast.admin2)
    client = cast.client("admin")
    assert client.post(f"/office/staff/{other.id}/deactivate/", headers=JSON).status_code == 404
    assert FirmStaff.objects.get(id=other.id).active
    response = client.post(
        "/office/assignments/",
        {"staff_id": str(other.id), "business_id": str(cast.A.id), "rights": "documents"},
        headers=JSON,
    )
    assert response.status_code == 404
    response = client.post(
        "/office/assignments/",
        {
            "staff_id": str(FirmStaff.objects.get(person=cast.clerk).id),
            "business_id": str(cast.C.id),
            "rights": "documents",
        },
        headers=JSON,
    )
    assert response.status_code == 404


def test_a_new_client_is_handled_by_every_member_of_staff(cast):
    response = cast.client("admin").post(
        "/office/clients/",
        {
            "name": "SYNTHETIC new client",
            "afm": str(uuid.uuid4().int)[:9],
            "owner_email": world.unique_email("owner"),
        },
        headers=JSON,
    )
    assert response.status_code == 201, response.content
    business = response.json()["business_id"]
    assert cast.client("clerk").get(f"/b/{business}/office/inbox/", headers=JSON).status_code == 200
    assert (
        cast.client("admin2").get(f"/b/{business}/office/inbox/", headers=JSON).status_code == 404
    )  # another firm


def test_a_new_client_reaches_every_device_of_its_creator(cast):
    """Only the device the administrator used got the new client; their other one could not open it."""
    computer, key = world.device(cast.admin, "admin computer")
    response = cast.client("admin").post(
        "/office/clients/",
        {
            "name": "SYNTHETIC new client",
            "afm": str(uuid.uuid4().int)[:9],
            "owner_email": world.unique_email("owner"),
        },
        headers=JSON,
    )
    assert response.status_code == 201, response.content
    other = world.browser(cast.admin, computer, key)
    assert other.get(f"/b/{response.json()['business_id']}/office/inbox/", headers=JSON).status_code == 200


@pytest.mark.parametrize("kads,kept", [("56.10.11, 47.29", ["4729", "561011"]), ("ΚΑΔ 56", None)])
def test_a_new_client_keeps_kad_codes_the_update_match_can_read(cast, kads, kept):
    response = cast.client("admin").post(
        "/office/clients/",
        {
            "name": "SYNTHETIC new client",
            "afm": str(uuid.uuid4().int)[:9],
            "owner_email": world.unique_email("owner"),
            "kads": kads,
        },
        headers=JSON,
    )
    if kept is None:  # refused whole: a code the match cannot read failed every match for this client
        assert response.status_code == 400 and response.json()["error"] == "invalid_kad"
        return
    assert response.status_code == 201, response.content
    with tenant_context(response.json()["business_id"]):
        assert Business.objects.get().kads == kept


@pytest.mark.parametrize(
    "path", ["people/", "office/inbox/", "office/publish/", "office/reminders/", "office/admin/"]
)
def test_each_page_marks_its_own_link_as_the_current_one(cast, path):
    html = cast.client("admin").get(cast.page(cast.A, path)).content.decode()
    assert (
        f'href="/b/{cast.A.id}/{path}" aria-current="page"' in html
    )  # read aloud, and the phone menu scrolls to it


def test_only_an_administrator_sees_the_forms_for_clients_and_staff(cast):
    # The forms have their own pages; the office menu links to them for an administrator only.
    admin = cast.client("admin")
    admin_page = admin.get("/office/").content.decode()
    assert 'href="/office/clients/"' in admin_page and 'href="/office/staff/"' in admin_page
    assert 'action="/office/clients/"' in admin.get("/office/clients/").content.decode()
    assert 'action="/office/staff/"' in admin.get("/office/staff/").content.decode()
    clerk = cast.client("clerk")
    clerk_page = clerk.get("/office/").content.decode()
    assert 'href="/office/clients/"' not in clerk_page and 'href="/office/staff/"' not in clerk_page
    assert clerk.get("/office/clients/").status_code == 403 and clerk.get("/office/staff/").status_code == 403


def test_a_new_member_of_staff_handles_every_client_from_one_link(cast):
    from tests.support.ceremony import Browser, link_parts

    response = cast.client("admin").post(
        "/office/staff/", {"email": world.unique_email("staff")}, headers=JSON
    )
    assert response.status_code == 201 and response.json()["clients"] == 2, response.content
    browser = Browser()
    assert browser.activate(*link_parts(response.json()["activation_url"]))[0].status_code == 200
    for business in (cast.A, cast.B):
        assert browser.get(cast.page(business, "office/inbox/"), headers=JSON).status_code == 200
    assert browser.get(cast.page(cast.C, "office/inbox/"), headers=JSON).status_code == 404


def test_a_member_of_staff_added_halfway_is_not_added_at_all(cast, monkeypatch):
    """A failure at the second client left the member of staff, the first client and a link whose secret was
    never shown, and sending the form again was refused as staff_exists."""
    from apps.accounts.models import Invitation
    from apps.businesses import services

    real, calls = services.assign_staff, []

    def second_fails(*args, **kwargs):
        calls.append(args)
        if len(calls) == 2:
            raise DomainError("device_revoked", status=401)  # the admin's device revoked meanwhile, say
        return real(*args, **kwargs)

    monkeypatch.setattr(services, "assign_staff", second_fails)
    email = world.unique_email("staff")
    assert cast.client("admin").post("/office/staff/", {"email": email}, headers=JSON).status_code == 401
    assert not FirmStaff.objects.filter(person__email=email).exists()
    assert not Invitation.objects.filter(person__email=email).exists()
    monkeypatch.setattr(services, "assign_staff", real)
    response = cast.client("admin").post("/office/staff/", {"email": email}, headers=JSON)
    assert (
        response.status_code == 201 and response.json()["clients"] == 2 and response.json()["activation_url"]
    )


def test_the_firm_overview_lists_only_this_persons_clients(cast):
    response = cast.client("clerk").get("/office/", headers=JSON)
    assert response.status_code == 200
    assert {row["id"] for row in response.json()["clients"]} == {str(cast.A.id)}
    response = cast.client("admin").get("/office/", headers=JSON)
    assert {row["id"] for row in response.json()["clients"]} == {str(cast.A.id), str(cast.B.id)}


def test_a_client_is_not_office(cast):
    client = cast.client("owner_a")
    assert client.get("/office/", headers=JSON).status_code == 403
    response = client.get(cast.page(cast.A, "office/inbox/"), headers=JSON)
    assert response.status_code == 403 and response.json()["error"] == "office_required"


# TENANT-04: the worker directory -------------------------------------------------------------------------------


def test_the_web_role_cannot_enumerate_businesses(cast):
    from core.directory import active_business_ids

    with pytest.raises(Exception, match="permission denied"):
        with transaction.atomic():
            active_business_ids()


def test_the_worker_list_returns_only_the_ids_on_its_own_key(cast):
    from django.test import Client
    from apps.accounts.models import ServiceCredential

    ServiceCredential.objects.filter(id=cast.worker.id).update(business_ids=[str(cast.A.id), str(cast.B.id)])
    with tenant_context(cast.B.id):
        Business.objects.filter(id=cast.B.id).update(active=False)
    response = Client(REMOTE_ADDR="127.0.0.1").get(
        "/internal/worker/businesses/", headers=world.worker_headers(cast.worker_token)
    )
    assert response.status_code == 200
    assert response.json() == {"businesses": [str(cast.A.id)]}


def test_the_worker_list_needs_the_private_network(cast):
    from django.test import Client

    response = Client(REMOTE_ADDR="203.0.113.9").get(
        "/internal/worker/businesses/", headers=world.worker_headers(cast.worker_token)
    )
    assert response.status_code == 403


# TENANT-05: stored objects keep their business -------------------------------------------------------------------


def test_a_file_staged_for_one_business_is_never_attached_in_another(cast):
    from apps.documents.services import receive_file

    staged = stage_bytes(b"synthetic", "a.txt", cast.A.id)
    with tenant_context(cast.B.id):
        with pytest.raises(DomainError) as refused:
            receive_file(staged, cast.owner_b)
    assert refused.value.code == "staged_file_wrong_business"


def test_a_stored_object_does_not_open_under_another_business(cast):
    from apps.documents.storage import read_object

    doc = stored_document(cast.A)
    doc.business_id = cast.B.id  # the same storage key, read as if it belonged to B
    with pytest.raises(Exception):
        read_object(doc)


def test_access_is_per_business_membership(cast):
    """A device opens what its person may open: owner_a's phone opens A, not B."""
    assert cast.client("owner_a").get(cast.page(cast.B), headers=JSON).status_code == 404
    with tenant_context(cast.B.id):
        with pytest.raises(Http404):
            from core.policy import membership_for

            membership_for(cast.owner_a)
