"""What people do through the app, as their browser does it: JSON requests by a signed-in person on their own
device."""

from core.tenancy import tenant_context
from apps.businesses.models import BusinessSettings, Membership
from .ceremony import JSON


def post(cast, who, path, data=None, business=None):
    return cast.client(who).post(
        cast.page(business or cast.A, path), data or {}, content_type="application/json", headers=JSON
    )


def task_form(cast, task, business=None, **fields):
    """A task's form as the office inbox page sends it: its fields, with what a page made now shows of the task
    (`seen`), so the form is a fresh one."""
    from apps.messaging.models import Task
    from core.views import task_seen

    with tenant_context((business or cast.A).id):
        return {"seen": task_seen(Task.objects.get(id=task.id)), **fields}


def page(cast, who, path, business=None):
    """A page as the browser gets it (HTML), with the context it was rendered from."""
    return cast.client(who).get(cast.page(business or cast.A, path))


def send(cast, who, body="SYNTHETIC question", **fields):
    """A message from `who` on the Messages page; `reply_to`, `required_right` and `document_id` as the page sends."""
    response = post(cast, who, "messages/send/", {"body": body, **fields})
    assert response.status_code == 201, response.content
    return response.json()["id"]


def set_rights(cast, label, rights, business="A"):
    with tenant_context(getattr(cast, business).id):
        Membership.objects.filter(id=cast.members[(label, business)].id).update(rights=sorted(rights))


def flags(cast, business="A", **values):
    """A business's switches (read_only, downloads_paused, ai_paused, voice_replies), set directly."""
    with tenant_context(getattr(cast, business).id):
        BusinessSettings.objects.update(**values)
