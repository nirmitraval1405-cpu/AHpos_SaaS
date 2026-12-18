from decimal import Decimal
from django.db import models
from django.utils import timezone

from apps.core.models import TenantModel


class CashShift(TenantModel):
    class Status(models.TextChoices):
        OPEN = "open", "Open"
        CLOSING = "closing", "Closing"
        CLOSED = "closed", "Closed"

    store = models.ForeignKey("tenants.Store", on_delete=models.PROTECT, related_name="cash_shifts")
    cashier = models.ForeignKey("accounts.User", on_delete=models.PROTECT, related_name="cash_shifts")
    opened_by = models.ForeignKey(
        "accounts.User", on_delete=models.PROTECT, related_name="opened_cash_shifts"
    )
    shift_code = models.CharField(max_length=24)
    opening_float = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    opening_denominations = models.JSONField(default=list, blank=True)
    opening_notes = models.TextField(blank=True)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.OPEN, db_index=True)
    opened_at = models.DateTimeField(default=timezone.now, db_index=True)
    closed_at = models.DateTimeField(null=True, blank=True)
    has_pending_ops = models.BooleanField(default=False)

    class Meta:
        ordering = ["-opened_at", "-id"]
        indexes = [
            models.Index(fields=["shop", "store", "status"]),
            models.Index(fields=["shop", "cashier", "status"]),
        ]
        constraints = [
            models.UniqueConstraint(fields=["shop", "shift_code"], name="unique_shift_code_per_shop"),
        ]

    def __str__(self):
        return f"{self.shift_code} ({self.cashier.username})"


class CashMovement(TenantModel):
    class MovementType(models.TextChoices):
        CASH_IN = "cash_in", "Cash In"
        CASH_OUT = "cash_out", "Cash Out"
        CREDIT_RECEIPT = "credit_receipt", "Cash Credit / Due Receipt"
        CASH_REFUND = "cash_refund", "Cash Refund"
        CASH_PAID_OUT = "cash_paid_out", "Cash Paid Out"
        ADJUSTMENT = "adjustment", "Authorized Adjustment"

    store = models.ForeignKey("tenants.Store", on_delete=models.PROTECT, related_name="cash_movements")
    shift = models.ForeignKey(CashShift, on_delete=models.PROTECT, related_name="movements")
    reference_no = models.CharField(max_length=28)
    movement_type = models.CharField(max_length=20, choices=MovementType.choices, db_index=True)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    reason = models.CharField(max_length=120)
    notes = models.TextField(blank=True)
    created_by = models.ForeignKey("accounts.User", on_delete=models.PROTECT, related_name="cash_movements")
    reference_sale = models.ForeignKey(
        "sales.Sale", null=True, blank=True, on_delete=models.SET_NULL, related_name="cash_movements"
    )
    is_reversal = models.BooleanField(default=False)
    reverses = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.PROTECT, related_name="reversals"
    )

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(fields=["shift", "movement_type"]),
            models.Index(fields=["shop", "store", "created_at"]),
        ]
        constraints = [
            models.UniqueConstraint(fields=["shop", "reference_no"], name="unique_cash_ref_per_shop"),
        ]

    def __str__(self):
        return f"{self.reference_no} · {self.get_movement_type_display()} · ₹{self.amount}"


class ShiftClosing(TenantModel):
    class VarianceStatus(models.TextChoices):
        BALANCED = "balanced", "Balanced"
        OVER = "over", "Cash Over"
        SHORT = "short", "Cash Short"

    class ReviewStatus(models.TextChoices):
        APPROVED = "approved", "Balanced / Auto-Approved"
        REQUIRES_REVIEW = "requires_review", "Requires Review"
        REVIEWED = "reviewed", "Reviewed by Admin"

    shift = models.OneToOneField(CashShift, on_delete=models.CASCADE, related_name="closing")
    opening_float = models.DecimalField(max_digits=12, decimal_places=2)
    cash_sales = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    cash_in = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    credit_receipts = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    cash_refunds = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    cash_out = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    cash_paid_out = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    non_cash_sales = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    expected_cash = models.DecimalField(max_digits=12, decimal_places=2)
    counted_cash = models.DecimalField(max_digits=12, decimal_places=2)
    variance = models.DecimalField(max_digits=12, decimal_places=2)
    variance_status = models.CharField(max_length=12, choices=VarianceStatus.choices)
    closing_notes = models.TextField(blank=True)
    variance_reason = models.TextField(blank=True)
    closed_by = models.ForeignKey("accounts.User", on_delete=models.PROTECT, related_name="closed_cash_shifts")
    closed_at = models.DateTimeField(default=timezone.now)
    review_status = models.CharField(max_length=20, choices=ReviewStatus.choices, default=ReviewStatus.APPROVED)
    reviewed_by = models.ForeignKey(
        "accounts.User", null=True, blank=True, on_delete=models.SET_NULL, related_name="reviewed_closings"
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    review_notes = models.TextField(blank=True)

    class Meta:
        ordering = ["-closed_at", "-id"]


class CashDenomination(models.Model):
    class Kind(models.TextChoices):
        NOTE = "note", "Note"
        COIN = "coin", "Coin"
        CUSTOM = "custom", "Custom"

    closing = models.ForeignKey(ShiftClosing, on_delete=models.CASCADE, related_name="denominations")
    kind = models.CharField(max_length=10, choices=Kind.choices, default=Kind.NOTE)
    label = models.CharField(max_length=20)
    denomination_value = models.DecimalField(max_digits=10, decimal_places=2)
    quantity = models.PositiveIntegerField(default=0)
    subtotal = models.DecimalField(max_digits=12, decimal_places=2)

    class Meta:
        ordering = ["-denomination_value", "kind", "id"]


class CashAuditLog(TenantModel):
    shift = models.ForeignKey(CashShift, on_delete=models.CASCADE, related_name="audit_logs")
    user = models.ForeignKey("accounts.User", null=True, on_delete=models.SET_NULL, related_name="cash_audit_logs")
    action = models.CharField(max_length=40, db_index=True)
    previous_value = models.JSONField(default=dict, blank=True)
    new_value = models.JSONField(default=dict, blank=True)
    reason = models.TextField(blank=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [models.Index(fields=["shift", "created_at"])]
