from django.db import models
from apps.core.models import TenantModel


class Party(TenantModel):
    code_prefix = "PT"

    store = models.ForeignKey(
        "tenants.Store", null=True, blank=True, on_delete=models.SET_NULL, related_name="%(class)ss"
    )
    name = models.CharField(max_length=150)
    code = models.CharField(
        "Code",
        max_length=30,
        blank=True,
        help_text="Leave blank to auto-generate (CS-00001).",
    )
    phone = models.CharField("Phone number", max_length=20, blank=True)
    email = models.EmailField(blank=True)
    tax_number = models.CharField(
        "Tax number (GSTIN)",
        max_length=20,
        blank=True,
        help_text="Optional. Only needed for business customers or suppliers.",
    )
    address = models.TextField(blank=True)
    shipping_address = models.TextField("Shipping address", blank=True)
    city = models.CharField("City", max_length=100, blank=True)
    state = models.CharField("State", max_length=60, blank=True)
    state_code = models.CharField("State Code", max_length=2, blank=True)
    country = models.CharField("Country", max_length=100, blank=True, default="India")
    notes = models.TextField("Notes", blank=True)
    is_active = models.BooleanField("Is active", default=True)

    class Meta:
        abstract = True

    def __str__(self):
        return self.name

    @classmethod
    def next_code(cls, shop) -> str:
        prefix = f"{cls.code_prefix}-"
        existing = (
            cls.objects.filter(shop=shop, code__startswith=prefix)
            .values_list("code", flat=True)
        )
        max_num = 0
        for code in existing:
            suffix = code[len(prefix):]
            if suffix.isdigit():
                max_num = max(max_num, int(suffix))
        candidate = f"{prefix}{max_num + 1:05d}"
        while cls.objects.filter(shop=shop, code__iexact=candidate).exists():
            max_num += 1
            candidate = f"{prefix}{max_num + 1:05d}"
        return candidate

    def save(self, *args, **kwargs):
        self.code = (self.code or "").strip()
        if not self.code and self.shop_id:
            self.code = self.next_code(self.shop)
        super().save(*args, **kwargs)


class Customer(Party):
    code_prefix = "CS"

    credit_limit = models.DecimalField(
        "Credit limit (₹)",
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        help_text="Maximum unpaid Udhar balance allowed (leave blank for unlimited).",
    )
    credit_balance = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    loyalty_points = models.PositiveIntegerField(default=0)


class Supplier(Party):
    code_prefix = "SP"

    opening_balance = models.DecimalField(
        "Opening payable balance (₹)",
        max_digits=12,
        decimal_places=2,
        default=0,
        help_text="Existing unpaid balance owed to this supplier at onboarding.",
    )
    payable_balance = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    credit_balance = models.DecimalField(max_digits=12, decimal_places=2, default=0)


class CustomerCreditLedger(TenantModel):
    class EntryType(models.TextChoices):
        CREDIT_SALE = "credit_sale", "Credit Sale (Udhar)"
        PAYMENT = "payment", "Due Settlement Payment"
        VOID_REVERSAL = "void_reversal", "Void / Return Reversal"
        ADJUSTMENT = "adjustment", "Manual Adjustment"

    customer = models.ForeignKey(Customer, on_delete=models.CASCADE, related_name="credit_ledger")
    store = models.ForeignKey("tenants.Store", null=True, blank=True, on_delete=models.SET_NULL)
    sale = models.ForeignKey("sales.Sale", null=True, blank=True, on_delete=models.SET_NULL, related_name="credit_entries")
    entry_type = models.CharField(max_length=20, choices=EntryType.choices, db_index=True)
    delta = models.DecimalField(max_digits=12, decimal_places=2)
    balance_after = models.DecimalField(max_digits=12, decimal_places=2)
    payment_mode = models.CharField(max_length=20, blank=True)
    reference_no = models.CharField(max_length=32)
    note = models.TextField(blank=True)
    created_by = models.ForeignKey("accounts.User", null=True, on_delete=models.SET_NULL)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [models.Index(fields=["shop", "customer", "created_at"])]


class LoyaltyTransaction(TenantModel):
    customer = models.ForeignKey(Customer, on_delete=models.CASCADE, related_name="loyalty_ledger")
    sale = models.ForeignKey("sales.Sale", null=True, blank=True, on_delete=models.SET_NULL, related_name="loyalty_entries")
    points_delta = models.IntegerField()
    balance_after = models.PositiveIntegerField()
    amount_value = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    note = models.CharField(max_length=200, blank=True)
    created_by = models.ForeignKey("accounts.User", null=True, on_delete=models.SET_NULL)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [models.Index(fields=["shop", "customer", "created_at"])]


class SupplierLedger(TenantModel):
    class EntryType(models.TextChoices):
        OPENING = "opening", "Opening Balance"
        PURCHASE = "purchase", "Purchase Bill"
        PAYMENT = "payment", "Supplier Payment"
        PURCHASE_RETURN = "purchase_return", "Purchase Return / Credit Note"
        DEBIT_ADJ = "debit_adj", "Debit Adjustment"
        CREDIT_ADJ = "credit_adj", "Credit Adjustment"
        PURCHASE_EDIT = "purchase_edit", "Purchase Edit Adjustment"

    supplier = models.ForeignKey(Supplier, on_delete=models.CASCADE, related_name="ledger_entries")
    store = models.ForeignKey("tenants.Store", null=True, blank=True, on_delete=models.SET_NULL)
    purchase = models.ForeignKey(
        "purchases.Purchase", null=True, blank=True, on_delete=models.SET_NULL, related_name="supplier_ledger_entries"
    )
    purchase_return = models.ForeignKey(
        "purchases.PurchaseReturn", null=True, blank=True, on_delete=models.SET_NULL, related_name="supplier_ledger_entries"
    )
    entry_type = models.CharField(max_length=24, choices=EntryType.choices, db_index=True)
    debit = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    credit = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    balance_after = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    payment_mode = models.CharField(max_length=24, blank=True)
    reference_no = models.CharField(max_length=48)
    note = models.TextField(blank=True)
    created_by = models.ForeignKey("accounts.User", null=True, on_delete=models.SET_NULL)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [models.Index(fields=["shop", "supplier", "created_at"])]
