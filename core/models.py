import uuid
from django.db import models
from .tenancy import current_scope
from .errors import DomainError


class TenantManager(models.Manager):
    def get_queryset(self):
        return super().get_queryset().filter(business_id=current_scope().business_id)


class TenantRecord(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    business = models.ForeignKey("businesses.Business", on_delete=models.PROTECT, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    objects = TenantManager()
    unscoped = models.Manager()

    class Meta:
        abstract = True
        constraints = [
            models.UniqueConstraint(fields=["business", "id"], name="%(app_label)s_%(class)s_tenant_id")
        ]

    def save(self, *args, **kwargs):
        scope = current_scope()
        if self.business_id and uuid.UUID(str(self.business_id)) != scope.business_id:
            raise DomainError("cross_tenant_write", status=404)
        self.business_id = scope.business_id
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{type(self).__name__}:{self.pk}"
