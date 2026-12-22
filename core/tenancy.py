"""A tenant context always owns a database transaction. SET LOCAL cannot leak through pooling."""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from uuid import UUID
from django.db import connection, transaction
from .errors import MissingTenant, DomainError


@dataclass(frozen=True)
class Scope:
    business_id: UUID
    actor_id: int | None


_scope: ContextVar[Scope | None] = ContextVar("techmerion_scope", default=None)


def current_scope() -> Scope:
    value = _scope.get()
    if value is None:
        raise MissingTenant()
    return value


def _set_sql(business: str, actor: str):
    if connection.vendor != "postgresql":
        raise RuntimeError("PostgreSQL is required; tenant tests must not silently use SQLite")
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT set_config('app.business_id', %s, true), set_config('app.actor_id', %s, true)",
            [business, actor],
        )


@contextmanager
def tenant_context(business_id, actor_id=None):
    business_id = UUID(str(business_id))
    previous = _scope.get()
    if previous and previous.business_id != business_id:
        raise DomainError("cross_tenant_nested_transaction", status=409)
    with transaction.atomic():
        _set_sql(str(business_id), str(actor_id or ""))
        token = _scope.set(Scope(business_id, actor_id))
        try:
            yield current_scope()
            # Reset on a normal exit only: after an error the rollback undoes the settings, and a reset on a
            # transaction the error aborted replaced that error with "current transaction is aborted".
            if not connection.needs_rollback:
                _set_sql(
                    str(previous.business_id) if previous else "",
                    str(previous.actor_id or "") if previous else "",
                )
        finally:
            _scope.reset(token)


@contextmanager
def identity_context(actor_id: int):
    """Only for the person's own membership directory; no tenant content access."""
    if _scope.get():
        raise DomainError("identity_context_inside_tenant")
    with transaction.atomic():
        _set_sql("", str(actor_id))
        yield
        if not connection.needs_rollback:  # as in tenant_context
            _set_sql("", "")
