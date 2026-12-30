from django.contrib.auth.models import AbstractUser
from django.db import models

PERMISSION_MODULES = (
    ("sales", "Sales"),
    ("products", "Products"),
    ("product_delete", "Delete / Restore Products"),
    ("product_purge", "Permanently Purge Products"),
    ("product_merge", "Merge Products"),
    ("product_import_export", "Import / Export Products"),
    ("inventory", "Inventory"),
    ("customers", "Customers"),
    ("suppliers", "Suppliers"),
    ("purchases", "Purchases"),
    ("payables_view", "View Supplier Payables"),
    ("supplier_payment_record", "Record Supplier Payments"),
    ("purchase_edit", "Edit Purchases"),
    ("purchase_approve", "Approve Purchase Modifications"),
    ("purchase_return_create", "Create Purchase Returns"),
    ("purchase_return_approve", "Approve Purchase Returns"),
    ("supplier_ledger_view", "View Supplier Ledger"),
    ("expenses", "Expenses"),
    ("reports", "Reports"),
    ("gst_view", "View GST Dashboard & Registers"),
    ("gst_manage", "Manage GST Settings, Rates & HSN"),
    ("gst_returns", "Export GST Returns & Credit/Debit Notes"),
    ("gst_itc", "Manage Purchase Input Tax Credit (ITC)"),
    ("cash_management", "Cash Management"),
    ("cash_audit", "Cash Audit & Variance Review"),
    ("cash_reopen", "Reopen Shifts & Adjust Opening Float"),
    ("settings", "Settings"),
    ("user_management", "User Management"),
    ("barcode_view", "View Barcode Printing"),
    ("barcode_generate", "Generate Barcodes"),
    ("barcode_modify", "Modify Existing Barcodes"),
    ("barcode_print", "Print Barcode Labels"),
    ("barcode_pdf", "Download Barcode PDF"),
    ("barcode_templates", "Manage Label Templates"),
)

DEFAULT_ROLE_PERMISSIONS = {
    "owner": {m: True for m, _ in PERMISSION_MODULES},
    "admin": {m: True for m, _ in PERMISSION_MODULES},
    "manager": {
        "sales": True,
        "products": True,
        "product_delete": True,
        "product_purge": True,
        "product_merge": True,
        "product_import_export": True,
        "inventory": True,
        "customers": True,
        "suppliers": True,
        "purchases": True,
        "payables_view": True,
        "supplier_payment_record": True,
        "purchase_edit": True,
        "purchase_approve": True,
        "purchase_return_create": True,
        "purchase_return_approve": True,
        "supplier_ledger_view": True,
        "expenses": True,
        "reports": True,
        "gst_view": True,
        "gst_manage": True,
        "gst_returns": True,
        "gst_itc": True,
        "cash_management": True,
        "cash_audit": True,
        "cash_reopen": True,
        "settings": False,
        "user_management": False,
        "barcode_view": True,
        "barcode_generate": True,
        "barcode_modify": True,
        "barcode_print": True,
        "barcode_pdf": True,
        "barcode_templates": True,
    },
    "cashier": {
        "sales": True,
        "products": True,
        "product_delete": False,
        "product_purge": False,
        "product_merge": False,
        "product_import_export": False,
        "inventory": False,
        "customers": True,
        "suppliers": False,
        "purchases": False,
        "payables_view": False,
        "supplier_payment_record": False,
        "purchase_edit": False,
        "purchase_approve": False,
        "purchase_return_create": False,
        "purchase_return_approve": False,
        "supplier_ledger_view": False,
        "expenses": False,
        "reports": False,
        "gst_view": False,
        "gst_manage": False,
        "gst_returns": False,
        "gst_itc": False,
        "cash_management": True,
        "cash_audit": False,
        "cash_reopen": False,
        "settings": False,
        "user_management": False,
        "barcode_view": True,
        "barcode_generate": False,
        "barcode_modify": False,
        "barcode_print": True,
        "barcode_pdf": False,
        "barcode_templates": False,
    },
    "custom": {m: False for m, _ in PERMISSION_MODULES},
}


class User(AbstractUser):
    class Role(models.TextChoices):
        OWNER = "owner", "Owner"
        ADMIN = "admin", "Admin"
        MANAGER = "manager", "Manager"
        CASHIER = "cashier", "Cashier"
        CUSTOM = "custom", "Custom Role"

    class PlatformRole(models.TextChoices):
        OWNER = "owner", "Platform Owner"
        SUPPORT = "support", "Technical Support"
        BILLING = "billing", "Billing & Subscriptions"
        VIEWER = "viewer", "Read-Only Auditor"

    shop = models.ForeignKey(
        "tenants.Shop", null=True, blank=True, on_delete=models.CASCADE, related_name="users"
    )
    store = models.ForeignKey(
        "tenants.Store", null=True, blank=True, on_delete=models.SET_NULL, related_name="staff_users"
    )
    role = models.CharField(max_length=12, choices=Role.choices, default=Role.CASHIER)
    platform_role = models.CharField(max_length=16, choices=PlatformRole.choices, default=PlatformRole.OWNER)
    custom_role_name = models.CharField(max_length=50, blank=True)
    phone = models.CharField(max_length=20, blank=True)
    avatar = models.FileField(upload_to="avatars/", blank=True)
    is_platform_operator = models.BooleanField(default=False)
    module_permissions = models.JSONField(default=dict, blank=True)
    two_factor_enabled = models.BooleanField(default=False)
    totp_secret = models.CharField(max_length=64, blank=True)

    @property
    def initials(self):
        parts = (self.get_full_name() or self.username).split()
        return (parts[0][0] + (parts[-1][0] if len(parts) > 1 else "")).upper()

    @property
    def role_label(self):
        if self.role == self.Role.CUSTOM and self.custom_role_name:
            return self.custom_role_name
        return self.get_role_display()

    def can_access_all_branches(self) -> bool:
        return self.role in (self.Role.OWNER, self.Role.ADMIN) or self.store_id is None

    def is_platform_admin(self) -> bool:
        return bool(
            self.is_active
            and self.is_superuser
            and (self.is_platform_operator or self.shop_id is None)
        )

    def can_impersonate_tenants(self) -> bool:
        return self.is_platform_admin() and self.platform_role in (
            self.PlatformRole.OWNER,
            self.PlatformRole.SUPPORT,
        )

    def effective_permissions(self) -> dict:
        defaults = dict(DEFAULT_ROLE_PERMISSIONS.get(self.role, DEFAULT_ROLE_PERMISSIONS["cashier"]))
        if self.role in (self.Role.OWNER, self.Role.ADMIN):
            return {m: True for m, _ in PERMISSION_MODULES}
        if isinstance(self.module_permissions, dict):
            for key, val in self.module_permissions.items():
                if key in defaults:
                    defaults[key] = bool(val)
        return defaults

    def has_module_perm(self, module: str) -> bool:
        if self.role == self.Role.OWNER:
            return True
        return bool(self.effective_permissions().get(module, False))
