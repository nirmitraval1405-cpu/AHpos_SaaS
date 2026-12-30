from django.db import models
from django.db.models import DecimalField, Sum, Value
from django.db.models.functions import Coalesce

from apps.core.models import TenantModel


class Category(TenantModel):
    parent = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.PROTECT, related_name="children"
    )
    name = models.CharField(max_length=100)
    description = models.CharField(max_length=250, blank=True)
    sort_order = models.PositiveIntegerField(default=0, db_index=True)
    is_hidden = models.BooleanField(default=False, db_index=True)

    class Meta:
        ordering = ["sort_order", "name", "id"]
        indexes = [models.Index(fields=["shop", "parent", "sort_order"])]

    def __str__(self):
        return self.name

    def descendant_ids(self) -> set[int]:
        """Return this category ID and all nested subcategory IDs within the same shop."""
        rows = list(Category.objects.filter(shop=self.shop).values_list("id", "parent_id"))
        by_parent: dict[int | None, list[int]] = {}
        for cid, pid in rows:
            by_parent.setdefault(pid, []).append(cid)
        seen = {self.pk}
        stack = [self.pk]
        while stack:
            cur = stack.pop()
            for child_id in by_parent.get(cur, ()):
                if child_id not in seen:
                    seen.add(child_id)
                    stack.append(child_id)
        return seen


class Brand(TenantModel):
    name = models.CharField(max_length=100)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class ProductQuerySet(models.QuerySet):
    def alive(self):
        return self.filter(is_deleted=False)

    def active_only(self):
        return self.filter(is_deleted=False, is_active=True)

    def deleted_only(self):
        return self.filter(is_deleted=True)

    def for_store(self, store=None):
        if store is None:
            return self
        moved_here = models.Exists(
            StockMovement.objects.filter(product_id=models.OuterRef("pk"), store=store)
        )
        cond = models.Q(store=store) | moved_here
        if store.includes_legacy():
            cond = cond | models.Q(store__isnull=True)
        return self.filter(cond)

    def with_stock(self, store=None):
        if store is None:
            return self.annotate(stock=Coalesce(
                Sum("movements__qty"), Value(0), output_field=DecimalField()))
        cond = models.Q(movements__store=store)
        if store.includes_legacy():
            cond = cond | models.Q(movements__store__isnull=True)
        return self.annotate(
            stock=Coalesce(Sum("movements__qty", filter=cond), Value(0), output_field=DecimalField()))


class Product(TenantModel):
    class ProductType(models.TextChoices):
        STANDARD = "standard", "Standard"
        VARIANT = "variant", "Variant"
        SERVICE = "service", "Service"
        BUNDLE = "bundle", "Bundle"

    store = models.ForeignKey(
        "tenants.Store", null=True, blank=True, on_delete=models.CASCADE, related_name="products"
    )
    category = models.ForeignKey(Category, null=True, blank=True, on_delete=models.SET_NULL)
    supplier = models.ForeignKey(
        "parties.Supplier", null=True, blank=True, on_delete=models.SET_NULL, related_name="supplied_products"
    )
    product_type = models.CharField(
        max_length=16, choices=ProductType.choices, default=ProductType.STANDARD, db_index=True
    )
    name = models.CharField(max_length=150)
    sku = models.CharField("SKU", max_length=50)
    barcode = models.CharField(max_length=50, blank=True)
    brand = models.CharField(max_length=100, blank=True)
    product_group = models.CharField(max_length=100, blank=True)
    variant = models.CharField(max_length=100, blank=True)
    colour = models.CharField(max_length=60, blank=True)
    size = models.CharField(max_length=60, blank=True)
    weight = models.CharField(max_length=40, blank=True)
    image = models.FileField(upload_to="product_images/", blank=True)
    mrp = models.DecimalField(
        "MRP", max_digits=10, decimal_places=2, null=True, blank=True,
        help_text="Maximum retail price. Sale price cannot be higher.",
    )
    cost_price = models.DecimalField(
        max_digits=10, decimal_places=2, default=0,
        help_text="The purchase cost of this product.",
    )
    sell_price = models.DecimalField(
        "Sale price", max_digits=10, decimal_places=2,
        help_text="The amount customers pay for this product.",
    )
    discount_pct = models.DecimalField(
        "Default discount %", max_digits=5, decimal_places=2, default=0,
    )
    gst_rate = models.DecimalField(
        "GST %", max_digits=4, decimal_places=2, default=0,
        help_text="GST rate applied to this product.",
    )
    hsn_code = models.CharField(
        "HSN code", max_length=20, blank=True,
        help_text="HSN classification used for tax reporting.",
    )
    tax_category = models.CharField(
        max_length=16,
        default="taxable",
        choices=[
            ("taxable", "Taxable"),
            ("exempt", "Exempt"),
            ("nil_rated", "Nil-Rated"),
            ("non_gst", "Non-GST"),
        ],
    )
    tax_inclusive = models.BooleanField(
        null=True, blank=True,
        help_text="Optional override: leave blank to follow Store tax pricing mode.",
    )
    cess_rate = models.DecimalField("Cess %", max_digits=5, decimal_places=2, default=0)
    is_exempt = models.BooleanField(default=False)
    unit = models.CharField("Unit", max_length=20, default="PCS", blank=True)
    tax_effective_from = models.DateField(null=True, blank=True)
    gst_tax_rate = models.ForeignKey(
        "gst.GSTTaxRate", null=True, blank=True, on_delete=models.SET_NULL, related_name="products"
    )
    woo_tax_class = models.CharField(
        "Woo tax class", max_length=100, blank=True,
        help_text="Optional WooCommerce tax class for website orders.",
    )
    reorder_level = models.DecimalField(max_digits=10, decimal_places=2, default=5)
    is_active = models.BooleanField(default=True, db_index=True)
    is_deleted = models.BooleanField(default=False, db_index=True)
    deleted_at = models.DateTimeField(null=True, blank=True)
    deleted_by = models.ForeignKey(
        "accounts.User", null=True, blank=True, on_delete=models.SET_NULL, related_name="deleted_products"
    )
    merged_into = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.SET_NULL, related_name="merged_sources"
    )

    objects = ProductQuerySet.as_manager()

    class Meta:
        indexes = [
            models.Index(fields=["shop", "is_deleted", "is_active", "name"]),
            models.Index(fields=["shop", "barcode"]),
            models.Index(fields=["shop", "category", "is_deleted"]),
            models.Index(fields=["shop", "created_at"]),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["shop", "sku"],
                condition=models.Q(is_deleted=False),
                name="unique_sku_per_shop",
            )
        ]

    def __str__(self):
        return self.name

    def stock_for_store(self, store=None):
        qs = self.movements.all()
        if store is not None:
            if getattr(store, "is_main", False):
                qs = qs.filter(models.Q(store=store) | models.Q(store__isnull=True))
            else:
                qs = qs.filter(store=store)
        return qs.aggregate(total=Coalesce(Sum("qty"), Value(0), output_field=DecimalField()))["total"]


class StockMovement(TenantModel):
    """Stock is never edited. Every change is a new row."""
    class Kind(models.TextChoices):
        OPENING = "opening", "Opening stock"
        ADJUSTMENT = "adjustment", "Adjustment"
        PURCHASE = "purchase", "Purchase"
        PURCHASE_RETURN = "purchase_return", "Purchase Return"
        SALE = "sale", "Sale"
        TRANSFER_OUT = "transfer_out", "Transfer Out"
        TRANSFER_IN = "transfer_in", "Transfer In"

    store = models.ForeignKey(
        "tenants.Store", null=True, blank=True, on_delete=models.SET_NULL, related_name="stock_movements"
    )
    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name="movements")
    qty = models.DecimalField(max_digits=10, decimal_places=2)
    kind = models.CharField(max_length=16, choices=Kind.choices)
    note = models.CharField(max_length=200, blank=True)

    class Meta:
        indexes = [models.Index(fields=["shop", "store", "product"])]


class StockTransfer(TenantModel):
    class Status(models.TextChoices):
        REQUESTED = "requested", "Requested"
        IN_TRANSIT = "in_transit", "In Transit"
        RECEIVED = "received", "Received"
        CANCELLED = "cancelled", "Cancelled"

    transfer_no = models.CharField(max_length=30)
    from_store = models.ForeignKey(
        "tenants.Store", on_delete=models.PROTECT, related_name="outgoing_transfers"
    )
    to_store = models.ForeignKey(
        "tenants.Store", on_delete=models.PROTECT, related_name="incoming_transfers"
    )
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.REQUESTED, db_index=True)
    notes = models.TextField(blank=True)
    requested_by = models.ForeignKey(
        "accounts.User", null=True, on_delete=models.SET_NULL, related_name="transfers_requested"
    )
    dispatched_by = models.ForeignKey(
        "accounts.User", null=True, blank=True, on_delete=models.SET_NULL, related_name="transfers_dispatched"
    )
    received_by = models.ForeignKey(
        "accounts.User", null=True, blank=True, on_delete=models.SET_NULL, related_name="transfers_received"
    )
    dispatched_at = models.DateTimeField(null=True, blank=True)
    received_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        constraints = [
            models.UniqueConstraint(fields=["shop", "transfer_no"], name="unique_transfer_no_per_shop")
        ]

    def __str__(self):
        return self.transfer_no


class StockTransferItem(models.Model):
    transfer = models.ForeignKey(StockTransfer, on_delete=models.CASCADE, related_name="items")
    product = models.ForeignKey(Product, on_delete=models.PROTECT)
    qty_requested = models.DecimalField(max_digits=10, decimal_places=2)
    qty_received = models.DecimalField(max_digits=10, decimal_places=2, default=0)

    def __str__(self):
        return f"{self.transfer.transfer_no}: {self.product.name} ({self.qty_requested})"


class ProductAuditLog(TenantModel):
    store = models.ForeignKey(
        "tenants.Store", null=True, blank=True, on_delete=models.SET_NULL, related_name="product_audit_logs"
    )
    product = models.ForeignKey(
        Product, null=True, blank=True, on_delete=models.SET_NULL, related_name="audit_logs"
    )
    product_name = models.CharField(max_length=150)
    product_sku = models.CharField(max_length=50, blank=True)
    actor = models.ForeignKey(
        "accounts.User", null=True, blank=True, on_delete=models.SET_NULL, related_name="product_audit_logs"
    )
    action = models.CharField(max_length=40, db_index=True)
    summary = models.CharField(max_length=255)
    details = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(fields=["shop", "created_at"]),
            models.Index(fields=["product", "created_at"]),
        ]

    def __str__(self):
        return f"{self.action}: {self.product_name}"


class LabelTemplate(TenantModel):
    store = models.ForeignKey(
        "tenants.Store", null=True, blank=True, on_delete=models.CASCADE, related_name="label_templates"
    )
    name = models.CharField(max_length=100)
    is_default = models.BooleanField(default=False)
    config = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(fields=["shop", "store", "name"], name="unique_label_template_per_store")
        ]

    def __str__(self):
        return self.name