"""The business routes as data, and a spy on the function each endpoint wraps, for tests that walk every route."""

import uuid
from contextlib import contextmanager
from config.routes import BUSINESS_ROUTES

SERVICE = {
    "import_api",
    "figures_api",
    "obligations_api",
    "worker_claim",
    "worker_heartbeat",
    "worker_input",
    "worker_result",
    "worker_media",
    "worker_fail",
}
SERVICE |= {"archive_list", "archive_item", "archive_bytes", "archive_ack"}  # the office archive
PERSON_ROUTES = [(route, name) for route, _fn, name in BUSINESS_ROUTES if name not in SERVICE]
SERVICE_ROUTES = [(route, name) for route, _fn, name in BUSINESS_ROUTES if name in SERVICE]


def service_token(cast, name):
    """The test key with the scope a service route needs."""
    if name.startswith("archive_"):
        return cast.archive_token
    return {
        "import_api": cast.publisher_token,
        "figures_api": cast.mydata_token,
        "obligations_api": cast.calendar_token,
    }.get(name, cast.worker_token)


def fill(route):
    values = {"object_id": uuid.uuid4(), "document_id": uuid.uuid4(), "kind": "message"}
    for key, value in values.items():
        route = route.replace(f"<uuid:{key}>", str(value)).replace(f"<str:{key}>", str(value))
    return route


def method(name):
    from core.http import ENDPOINTS
    import core.views  # noqa: F401  (registers the endpoints)

    return ENDPOINTS[name]["methods"][0]


def view(name):
    import core.views

    return getattr(core.views, next(fn for _r, fn, n in BUSINESS_ROUTES if n == name))


@contextmanager
def handler_spy(wrapped):
    """Records every call of the function an endpoint wraps (the closure cell the decorator calls)."""
    calls = []
    cell = next(c for c in wrapped.__closure__ if c.cell_contents is wrapped.__wrapped__)
    original = cell.cell_contents

    def spy(*args, **kwargs):
        calls.append(args[1:])
        return original(*args, **kwargs)

    cell.cell_contents = spy
    try:
        yield calls
    finally:
        cell.cell_contents = original
