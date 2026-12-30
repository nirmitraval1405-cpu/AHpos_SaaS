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
    taxable_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    cgst_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    sgst_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    igst_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    utgst_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    cess_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    tax = models.DecimalField(max_digits=12, decimal_places=2)
    round_off = models.DecimalField(max_digits=6, decimal_places=2, default=0)
    total = models.DecimalField(max_digits=12, decimal_places=2)
    supply_type = models.CharField(max_length=10, default="intra")
    place_of_supply = models.CharField(max_length=80, blank=True)
    place_of_supply_code = models.CharField(max_length=2, blank=True)
    invoice_type = models.CharField(max_length=5, default="b2c")
    is_reverse_charge = models.BooleanField(default=False)
    supplier_gstin_snapshot = models.CharField(max_length=15, blank=True)
    customer_gstin_snapshot = models.CharField(max_length=20, blank=True)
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
    hsn_code = models.CharField(max_length=20, blank=True)
    unit = models.CharField(max_length=20, default="PCS", blank=True)
    tax_category = models.CharField(max_length=16, default="taxable")
    qty = models.DecimalField(max_digits=10, decimal_places=2)
    price = models.DecimalField(max_digits=10, decimal_places=2)    # price at sale time
    discount_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    taxable_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    gst_rate = models.DecimalField(max_digits=4, decimal_places=2)
    cgst_rate = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    sgst_rate = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    igst_rate = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    utgst_rate = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    cess_rate = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    cgst_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    sgst_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    igst_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    utgst_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    cess_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    tax_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    returned_qty = models.DecimalField(max_digits=10, decimal_places=2, default=0)

    @property
    def line_total(self):
        return (self.qty * self.price).quantize(Decimal("0.01"))

    @property
    def returnable_qty(self):
        return max(Decimal("0.00"), (self.qty - self.returned_qty).quantize(Decimal("0.01")))


class Payment(models.Model):
    sale = models.ForeignKey(Sale, on_delete=models.CASCADE, related_name="payments")
    mode = models.CharField(max_length=20)     # cash / upi / card / cheque / bank_transfer / wallet / credit / other
    amount = models.DecimalField(max_digits=12, decimal_places=2)