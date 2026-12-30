from decimal import Decimal
from django.db import models
from django.utils import timezone
from apps.core.models import TenantModel

ZERO = Decimal("0.00")


class Purchase(TenantModel):
    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        POSTED = "posted", "Posted"

    class ITCStatus(models.TextChoices):
        UNVERIFIED = "unverified", "Unverified ITC"
        ELIGIBLE = "eligible", "Eligible ITC"
        INELIGIBLE = "ineligible", "Ineligible ITC"

    store = models.ForeignKey("tenants.Store", null=True, blank=True, on_delete=models.SET_NULL, related_name="purchases")
    supplier = models.ForeignKey("parties.Supplier", on_delete=models.PROTECT)
    supplier_gstin = models.CharField(max_length=15, blank=True)
    place_of_supply_code = models.CharField(max_length=2, blank=True)
    supply_type = models.CharField(max_length=10, default="intra")
    is_reverse_charge = models.BooleanField(default=False)
    itc_status = models.CharField(max_length=16, choices=ITCStatus.choices, default=ITCStatus.UNVERIFIED, db_index=True)
    bill_no = models.CharField(max_length=50, blank=True)
    date = models.DateField(default=timezone.localdate)
    due_date = models.DateField(null=True, blank=True)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.POSTED, db_index=True)
    subtotal = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    discount = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    cgst_amount = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    sgst_amount = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    igst_amount = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    utgst_amount = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    cess_amount = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    tax_amount = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    additional_charges = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    total = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    paid_amount = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    credit_applied = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    returned_amount = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    notes = models.TextField(blank=True)
    is_locked = models.BooleanField(default=False)
    posted_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(
        "accounts.User", null=True, blank=True, on_delete=models.SET_NULL, related_name="purchases_created"
    )

    @property
    def effective_settled(self) -> Decimal:
        return (self.paid_amount + self.credit_applied + self.returned_amount).quantize(Decimal("0.01"))

    @property
    def outstanding_amount(self) -> Decimal:
        if self.status == self.Status.DRAFT:
            return ZERO
        return max(ZERO, (self.total - self.effective_settled).quantize(Decimal("0.01")))

    @property
    def payment_status(self) -> str:
        if self.status == self.Status.DRAFT:
            return "draft"
        out = self.outstanding_amount
        if out <= ZERO:
            return "paid"
        if self.due_date and self.due_date < timezone.localdate():
            return "overdue"
        if self.paid_amount > ZERO or self.credit_applied > ZERO:
            return "partial"
        return "unpaid"

    @property
    def payment_status_label(self) -> str:
        return {
            "draft": "Draft",
            "paid": "Fully Paid",
            "partial": "Partially Paid",
            "overdue": "Overdue",
            "unpaid": "Unpaid",
        }[self.payment_status]


class PurchaseItem(models.Model):
    purchase = models.ForeignKey(Purchase, on_delete=models.CASCADE, related_name="items")
    product = models.ForeignKey("catalog.Product", on_delete=models.PROTECT)
    hsn_code = models.CharField(max_length=20, blank=True)
    qty = models.DecimalField(max_digits=10, decimal_places=2)
    cost_price = models.DecimalField(max_digits=10, decimal_places=2)
    discount = models.DecimalField(max_digits=10, decimal_places=2, default=ZERO)
    gst_rate = models.DecimalField(max_digits=5, decimal_places=2, default=ZERO)
    cess_rate = models.DecimalField(max_digits=5, decimal_places=2, default=ZERO)
    cgst_amount = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    sgst_amount = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    igst_amount = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    utgst_amount = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    cess_amount = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    gst_amount = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    line_total = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    returned_qty = models.DecimalField(max_digits=10, decimal_places=2, default=ZERO)

    @property
    def returnable_qty(self) -> Decimal:
        return max(ZERO, (self.qty - self.returned_qty).quantize(Decimal("0.01")))

    @property
    def effective_unit_cost(self) -> Decimal:
        if self.qty <= ZERO:
            return ZERO
        net_base = max(ZERO, (self.qty * self.cost_price) - self.discount)
        return (net_base / self.qty).quantize(Decimal("0.01"))


class PurchasePayment(TenantModel):
    class Mode(models.TextChoices):
        CASH = "cash", "Cash"
        BANK_TRANSFER = "bank_transfer", "Bank Transfer"
        UPI = "upi", "UPI"
        CHEQUE = "cheque", "Cheque"
        OTHER = "other", "Other"

    purchase = models.ForeignKey(
        Purchase, null=True, blank=True, on_delete=models.PROTECT, related_name="payments"
    )
    supplier = models.ForeignKey("parties.Supplier", on_delete=models.PROTECT, related_name="payments")
    store = models.ForeignKey("tenants.Store", null=True, blank=True, on_delete=models.SET_NULL)
    payment_no = models.CharField(max_length=32)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    credit_used = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    payment_mode = models.CharField(max_length=20, choices=Mode.choices, default=Mode.CASH)
    payment_date = models.DateField(default=timezone.localdate, db_index=True)
    reference_no = models.CharField(max_length=80, blank=True)
    notes = models.TextField(blank=True)
    idempotency_key = models.UUIDField(null=True, blank=True)
    created_by = models.ForeignKey("accounts.User", null=True, on_delete=models.SET_NULL)

    class Meta:
        ordering = ["-payment_date", "-id"]
        constraints = [
            models.UniqueConstraint(fields=["shop", "payment_no"], name="unique_supplier_pay_no"),
            models.UniqueConstraint(
                fields=["shop", "idempotency_key"],
                condition=models.Q(idempotency_key__isnull=False),
                name="unique_supplier_pay_idem_key",
            ),
        ]


class PurchaseReturn(TenantModel):
    class Reason(models.TextChoices):
        DAMAGED = "damaged", "Damaged Goods"
        WRONG_PRODUCT = "wrong_product", "Wrong Product"
        EXCESS_QTY = "excess_qty", "Excess Quantity"
        EXPIRED = "expired", "Expired Goods"
        QUALITY = "quality", "Quality Issues"
        OTHER = "other", "Other"

    class Status(models.TextChoices):
        PENDING = "pending", "Pending Approval"
        APPROVED = "approved", "Approved & Posted"

    purchase = models.ForeignKey(Purchase, on_delete=models.PROTECT, related_name="returns")
    supplier = models.ForeignKey("parties.Supplier", on_delete=models.PROTECT, related_name="purchase_returns")
    store = models.ForeignKey("tenants.Store", null=True, blank=True, on_delete=models.SET_NULL)
    return_no = models.CharField(max_length=32)
    return_date = models.DateField(default=timezone.localdate, db_index=True)
    reason = models.CharField(max_length=20, choices=Reason.choices, default=Reason.DAMAGED)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.PENDING, db_index=True)
    subtotal = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    tax_amount = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    total = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    payable_reduced = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    supplier_credit_added = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    notes = models.TextField(blank=True)
    created_by = models.ForeignKey(
        "accounts.User", null=True, on_delete=models.SET_NULL, related_name="purchase_returns_created"
    )
    approved_by = models.ForeignKey(
        "accounts.User", null=True, blank=True, on_delete=models.SET_NULL, related_name="purchase_returns_approved"
    )
    approved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-return_date", "-id"]
        constraints = [
            models.UniqueConstraint(fields=["shop", "return_no"], name="unique_purchase_return_no"),
        ]


class PurchaseReturnItem(models.Model):
    purchase_return = models.ForeignKey(PurchaseReturn, on_delete=models.CASCADE, related_name="items")
    purchase_item = models.ForeignKey(PurchaseItem, on_delete=models.PROTECT, related_name="return_items")
    product = models.ForeignKey("catalog.Product", on_delete=models.PROTECT)
    qty = models.DecimalField(max_digits=10, decimal_places=2)
    unit_cost = models.DecimalField(max_digits=10, decimal_places=2)
    gst_rate = models.DecimalField(max_digits=5, decimal_places=2, default=ZERO)
    gst_amount = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    line_total = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)


class PurchaseAuditLog(TenantModel):
    purchase = models.ForeignKey(Purchase, on_delete=models.CASCADE, related_name="audit_logs")
    user = models.ForeignKey("accounts.User", null=True, on_delete=models.SET_NULL)
    action = models.CharField(max_length=40)
    before_data = models.JSONField(default=dict, blank=True)
    after_data = models.JSONField(default=dict, blank=True)
    reason = models.TextField(blank=True)

    class Meta:
        ordering = ["-created_at", "-id"]
