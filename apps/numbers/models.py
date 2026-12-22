import hashlib
import json
from decimal import Decimal
from types import MappingProxyType
from django.db import models
from core.models import TenantRecord
from core.runtime import decrypt_text


class Dataset(TenantRecord):
    title = models.CharField(max_length=220, default="", blank=True)  # as long as an approved Version.title
    source = models.CharField(max_length=40, default="", blank=True)
    period = models.CharField(max_length=7, default="", blank=True)
    version = models.ForeignKey(
        "publishing.Version", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    figures_enc = models.BinaryField(default=bytes, blank=True)
    source_sha256 = models.CharField(max_length=64, default="", blank=True)

    @property
    def figures(self):
        if not self.figures_enc:
            return {}
        return json.loads(
            decrypt_text(self.figures_enc, "dataset-figures", self.business_id, self.id) or "{}"
        )


class MonthFigures(TenantRecord):
    """One month of a client's income and expenses, the first thing the client sees. Entered by
    the office, or sent by the office's own systems through api/figures/; provisional until the office closes the
    month, then final. What the office entered, final or not, is changed only by the office. `as_of` is the last day
    the figures cover. A quarter instead of a month for a client the office set to quarters, with the period's VAT,
    always provisional until final, and no income while myDATA's two sources of it disagree ("he must not see the
    income if it was not confirmed"). Income, expenses and VAT rest encrypted in `figures_enc` (purpose
    `month-figures`), covered by `rekey_data`. The VAT of the income and the VAT of the expenses, each optional, rest
    there too; a period saved before them has neither."""

    month = models.CharField(max_length=7)  # YYYY-MM, or YYYY-Qn for a client with quarters
    figures_enc = models.BinaryField(default=bytes, blank=True)
    # "office": typed on the client's page; "mydata": sent by the office's systems through api/figures/.
    source = models.CharField(max_length=12, default="office")
    final = models.BooleanField(default=False)
    as_of = models.DateField()
    # The delivery of the report these figures came with (services.save_month, `report`), None for figures the
    # office typed, for those its systems sent with no report, and for those saved before this was kept: whose
    # figures the client reads.
    report = models.ForeignKey(
        "publishing.Submission", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )

    class Meta(TenantRecord.Meta):
        constraints = TenantRecord.Meta.constraints + [
            models.UniqueConstraint(fields=["business", "month"], name="numbers_monthfigures_month"),
        ]

    def _amounts(self):
        if not self.figures_enc:
            return MappingProxyType(
                {
                    "income": None,
                    "expenses": Decimal("0.00"),
                    "vat": None,
                    "income_vat": None,
                    "expenses_vat": None,
                }
            )
        # Decoded once for the sealed figures this row holds: every amount read decrypted them again, 23 times for
        # the first page of a client with three months. Kept with the sealed bytes
        # and the row's id they were opened under, so other figures on the same row (a save, a reload) are decoded
        # afresh; the amounts are never kept longer than the row itself.
        sealed = (bytes(self.figures_enc), self.business_id, self.id)
        held = self.__dict__.get("_decoded")
        if held and held[0] == sealed:
            return held[1]
        raw = json.loads(decrypt_text(self.figures_enc, "month-figures", self.business_id, self.id) or "{}")

        def optional(name):
            return None if raw.get(name) is None else Decimal(str(raw[name]))

        amounts = MappingProxyType(
            {
                "income": optional("income"),
                "expenses": Decimal(str(raw["expenses"])),
                "vat": optional("vat"),
                "income_vat": optional("income_vat"),
                "expenses_vat": optional("expenses_vat"),
            }
        )
        self.__dict__["_decoded"] = (sealed, amounts)
        return amounts

    @property
    def income(self):
        return self._amounts()["income"]

    @property
    def expenses(self):
        return self._amounts()["expenses"]

    @property
    def vat(self):
        return self._amounts()["vat"]

    @property
    def income_vat(self):
        return self._amounts()["income_vat"]

    @property
    def expenses_vat(self):
        return self._amounts()["expenses_vat"]

    @property
    def result(self):
        amounts = self._amounts()
        return None if amounts["income"] is None else amounts["income"] - amounts["expenses"]

    @property
    def seen(self):
        """A mark of the figures as a page showed them, sent back with «Οριστικοποίηση»: figures that changed since
        (a sync, a colleague) are not the ones the office checked (services.finalize_month)."""
        amounts = self._amounts()
        shown = (self.month, amounts["income"], amounts["expenses"], amounts["vat"], self.as_of, self.source)
        # The two VAT amounts count only where there are any: a period without them keeps the mark it had.
        if amounts["income_vat"] is not None or amounts["expenses_vat"] is not None:
            shown += (amounts["income_vat"], amounts["expenses_vat"])
        return hashlib.sha256("|".join(str(value) for value in shown).encode()).hexdigest()[:32]
