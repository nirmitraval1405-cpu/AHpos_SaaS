from decimal import Decimal
from django.db import models
from apps.core.models import TenantModel


class InvoiceSequence(TenantModel):
    store = models.ForeignKey(
        "tenants.Store", null=True, blank=True, on_delete=models.CASCADE, related_name="invoice_sequences"
    )
    year = models.CharField(max_length=5)      # "26-27"
    last_no = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["shop", "store", "year"], name="one_seq_per_store_year"),
            models.UniqueConstraint(
                fields=["shop", "year"],
                condition=models.Q(store__isnull=True),
                name="one_legacy_seq_per_year",
            ),
        ]


class Sale(TenantModel):
    store = models.ForeignKey("tenants.Store", null=True, blank=True, on_delete=models.SET_NULL, related_name="sales")
    shift = models.ForeignKey("cash.CashShift", null=True, blank=True, on_delete=models.SET_NULL, related_name="sales")
    invoice_no = models.CharField(max_length=20)
    key = models.UUIDField()                   # stops double-click duplicate bills
    customer = models.ForeignKey("parties.Customer", null=True, blank=True, on_delete=models.PROTECT)
    user = models.ForeignKey("accounts.User", on_delete=models.PROTECT)
    subtotal = models.DecimalField(max_digits=12, decimal_places=2)
    discount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    tax = models.DecimalField(max_digits=12, decimal_places=2)
    total = models.DecimalField(max_digits=12, decimal_places=2)
    paid_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    due_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    loyalty_points_earned = models.PositiveIntegerField(default=0)
    loyalty_points_redeemed = models.PositiveIntegerField(default=0)
    loyalty_discount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    note = models.TextField(blank=True)
    is_void = models.BooleanField(default=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["shop", "store", "invoice_no"], name="unique_invoice"),
            models.UniqueConstraint(fields=["shop", "key"], name="unique_sale_key"),
        ]


class SaleItem(models.Model):
    sale = models.ForeignKey(Sale, on_delete=models.CASCADE, related_name="items")
    product = models.ForeignKey("catalog.Product", on_delete=models.PROTECT)
    qty = models.DecimalField(max_digits=10, decimal_places=2)
    price = models.DecimalField(max_digits=10, decimal_places=2)    # price at sale time
    gst_rate = models.DecimalField(max_digits=4, decimal_places=2)

    @property
    def line_total(self):
        return (self.qty * self.price).quantize(Decimal("0.01"))


class Payment(models.Model):
    sale = models.ForeignKey(Sale, on_delete=models.CASCADE, related_name="payments")
    mode = models.CharField(max_length=20)     # cash / upi / card / cheque / bank_transfer / wallet / credit / other
    amount = models.DecimalField(max_digits=12, decimal_places=2)