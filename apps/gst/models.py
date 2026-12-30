from decimal import Decimal
from django.db import models
from django.utils import timezone

from apps.core.models import TenantModel

ZERO = Decimal("0.00")


class GSTRegistration(TenantModel):
    class RegistrationType(models.TextChoices):
        REGULAR = "regular", "Regular"
        COMPOSITION = "composition", "Composition"
        UNREGISTERED = "unregistered", "Unregistered"

    store = models.ForeignKey(
        "tenants.Store", null=True, blank=True, on_delete=models.SET_NULL, related_name="gst_registrations"
    )
    legal_name = models.CharField(max_length=150)
    trade_name = models.CharField(max_length=150, blank=True)
    registration_type = models.CharField(
        max_length=20, choices=RegistrationType.choices, default=RegistrationType.REGULAR
    )
    gstin = models.CharField("GSTIN", max_length=15, blank=True)
    pan = models.CharField("PAN", max_length=10, blank=True)
    state_name = models.CharField(max_length=80, blank=True)
    state_code = models.CharField(max_length=2, blank=True)
    registered_address = models.TextField(blank=True)
    registration_date = models.DateField(null=True, blank=True)
    default_place_of_supply = models.CharField(max_length=2, blank=True)
    is_default = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["-is_default", "legal_name", "id"]
        indexes = [models.Index(fields=["shop", "is_active", "is_default"])]

    def __str__(self):
        return f"{self.trade_name or self.legal_name} ({self.gstin or self.registration_type})"


class GSTTaxRate(TenantModel):
    class TaxCategory(models.TextChoices):
        TAXABLE = "taxable", "Taxable"
        EXEMPT = "exempt", "Exempt"
        NIL_RATED = "nil_rated", "Nil-Rated"
        NON_GST = "non_gst", "Non-GST"

    name = models.CharField(max_length=80)
    tax_category = models.CharField(
        max_length=16, choices=TaxCategory.choices, default=TaxCategory.TAXABLE
    )
    cgst_rate = models.DecimalField(max_digits=5, decimal_places=2, default=ZERO)
    sgst_rate = models.DecimalField(max_digits=5, decimal_places=2, default=ZERO)
    igst_rate = models.DecimalField(max_digits=5, decimal_places=2, default=ZERO)
    utgst_applicable = models.BooleanField(default=True)
    utgst_rate = models.DecimalField(max_digits=5, decimal_places=2, default=ZERO)
    cess_rate = models.DecimalField(max_digits=5, decimal_places=2, default=ZERO)
    effective_from = models.DateField(default=timezone.localdate)
    effective_to = models.DateField(null=True, blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["igst_rate", "name"]
        indexes = [models.Index(fields=["shop", "is_active", "effective_from"])]

    def __str__(self):
        return f"{self.name} ({self.total_gst_rate}%)"

    @property
    def total_gst_rate(self) -> Decimal:
        if self.tax_category != self.TaxCategory.TAXABLE:
            return ZERO
        return (self.igst_rate or (self.cgst_rate + self.sgst_rate)).quantize(Decimal("0.01"))

    def is_effective_on(self, on_date=None) -> bool:
        d = on_date or timezone.localdate()
        if not self.is_active:
            return False
        if self.effective_from and d < self.effective_from:
            return False
        if self.effective_to and d > self.effective_to:
            return False
        return True


class HSNCode(TenantModel):
    class Kind(models.TextChoices):
        HSN = "HSN", "HSN (Goods)"
        SAC = "SAC", "SAC (Services)"

    code = models.CharField(max_length=12)
    kind = models.CharField(max_length=4, choices=Kind.choices, default=Kind.HSN)
    description = models.CharField(max_length=255)
    tax_category = models.CharField(
        max_length=16, choices=GSTTaxRate.TaxCategory.choices, default=GSTTaxRate.TaxCategory.TAXABLE
    )
    default_gst_rate = models.DecimalField(max_digits=5, decimal_places=2, default=ZERO)
    cess_rate = models.DecimalField(max_digits=5, decimal_places=2, default=ZERO)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["code"]
        constraints = [
            models.UniqueConstraint(fields=["shop", "code"], name="unique_hsn_per_shop")
        ]

    def __str__(self):
        return f"{self.code} - {self.description}"


class SalesReturn(TenantModel):
    class RefundMode(models.TextChoices):
        CASH = "cash", "Cash Refund"
        UPI = "upi", "UPI Refund"
        BANK = "bank_transfer", "Bank Transfer"
        CREDIT_NOTE = "credit_note", "Customer Credit Balance / Adjust"

    store = models.ForeignKey("tenants.Store", null=True, blank=True, on_delete=models.SET_NULL)
    sale = models.ForeignKey("sales.Sale", on_delete=models.PROTECT, related_name="sales_returns")
    customer = models.ForeignKey("parties.Customer", null=True, blank=True, on_delete=models.SET_NULL)
    return_no = models.CharField(max_length=32)
    return_date = models.DateField(default=timezone.localdate, db_index=True)
    reason = models.CharField(max_length=200)
    refund_mode = models.CharField(max_length=20, choices=RefundMode.choices, default=RefundMode.CASH)
    taxable_amount = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    cgst_amount = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    sgst_amount = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    igst_amount = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    utgst_amount = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    cess_amount = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    tax_amount = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    total = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    created_by = models.ForeignKey("accounts.User", null=True, on_delete=models.SET_NULL)

    class Meta:
        ordering = ["-return_date", "-id"]
        constraints = [
            models.UniqueConstraint(fields=["shop", "return_no"], name="unique_sales_return_no")
        ]


class SalesReturnItem(models.Model):
    sales_return = models.ForeignKey(SalesReturn, on_delete=models.CASCADE, related_name="items")
    sale_item = models.ForeignKey("sales.SaleItem", on_delete=models.PROTECT, related_name="return_items")
    product = models.ForeignKey("catalog.Product", on_delete=models.PROTECT)
    hsn_code = models.CharField(max_length=20, blank=True)
    qty = models.DecimalField(max_digits=10, decimal_places=2)
    unit_price = models.DecimalField(max_digits=10, decimal_places=2)
    gst_rate = models.DecimalField(max_digits=5, decimal_places=2, default=ZERO)
    cgst_rate = models.DecimalField(max_digits=5, decimal_places=2, default=ZERO)
    sgst_rate = models.DecimalField(max_digits=5, decimal_places=2, default=ZERO)
    igst_rate = models.DecimalField(max_digits=5, decimal_places=2, default=ZERO)
    utgst_rate = models.DecimalField(max_digits=5, decimal_places=2, default=ZERO)
    cess_rate = models.DecimalField(max_digits=5, decimal_places=2, default=ZERO)
    taxable_amount = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    cgst_amount = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    sgst_amount = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    igst_amount = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    utgst_amount = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    cess_amount = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    tax_amount = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    line_total = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)


class CreditNote(TenantModel):
    store = models.ForeignKey("tenants.Store", null=True, blank=True, on_delete=models.SET_NULL)
    note_no = models.CharField(max_length=32)
    issue_date = models.DateField(default=timezone.localdate, db_index=True)
    sale = models.ForeignKey("sales.Sale", null=True, blank=True, on_delete=models.PROTECT, related_name="credit_notes")
    sales_return = models.OneToOneField(
        SalesReturn, null=True, blank=True, on_delete=models.SET_NULL, related_name="credit_note"
    )
    customer = models.ForeignKey("parties.Customer", null=True, blank=True, on_delete=models.SET_NULL)
    party_name = models.CharField(max_length=150)
    party_gstin = models.CharField(max_length=20, blank=True)
    place_of_supply_code = models.CharField(max_length=2, blank=True)
    supply_type = models.CharField(max_length=10, default="intra")
    taxable_amount = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    cgst_amount = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    sgst_amount = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    igst_amount = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    utgst_amount = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    cess_amount = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    total = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    reason = models.CharField(max_length=255)
    created_by = models.ForeignKey("accounts.User", null=True, on_delete=models.SET_NULL)

    class Meta:
        ordering = ["-issue_date", "-id"]
        constraints = [models.UniqueConstraint(fields=["shop", "note_no"], name="unique_gst_credit_note")]


class DebitNote(TenantModel):
    store = models.ForeignKey("tenants.Store", null=True, blank=True, on_delete=models.SET_NULL)
    note_no = models.CharField(max_length=32)
    issue_date = models.DateField(default=timezone.localdate, db_index=True)
    purchase = models.ForeignKey(
        "purchases.Purchase", null=True, blank=True, on_delete=models.PROTECT, related_name="debit_notes"
    )
    purchase_return = models.OneToOneField(
        "purchases.PurchaseReturn", null=True, blank=True, on_delete=models.SET_NULL, related_name="debit_note"
    )
    supplier = models.ForeignKey("parties.Supplier", null=True, blank=True, on_delete=models.SET_NULL)
    party_name = models.CharField(max_length=150)
    party_gstin = models.CharField(max_length=20, blank=True)
    place_of_supply_code = models.CharField(max_length=2, blank=True)
    supply_type = models.CharField(max_length=10, default="intra")
    taxable_amount = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    cgst_amount = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    sgst_amount = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    igst_amount = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    utgst_amount = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    cess_amount = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    total = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    reason = models.CharField(max_length=255)
    created_by = models.ForeignKey("accounts.User", null=True, on_delete=models.SET_NULL)

    class Meta:
        ordering = ["-issue_date", "-id"]
        constraints = [models.UniqueConstraint(fields=["shop", "note_no"], name="unique_gst_debit_note")]


class ITCAdjustment(TenantModel):
    purchase = models.ForeignKey("purchases.Purchase", on_delete=models.CASCADE, related_name="itc_adjustments")
    previous_status = models.CharField(max_length=16, blank=True)
    new_status = models.CharField(max_length=16)
    cgst_adj = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    sgst_adj = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    igst_adj = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    utgst_adj = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    cess_adj = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    reason = models.CharField(max_length=255)
    adjusted_by = models.ForeignKey("accounts.User", null=True, on_delete=models.SET_NULL)

    class Meta:
        ordering = ["-created_at", "-id"]


class GSTAuditLog(TenantModel):
    user = models.ForeignKey("accounts.User", null=True, on_delete=models.SET_NULL)
    action = models.CharField(max_length=60, db_index=True)
    target_type = models.CharField(max_length=60)
    target_id = models.CharField(max_length=64, blank=True)
    details = models.JSONField(default=dict, blank=True)
    note = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ["-created_at", "-id"]
