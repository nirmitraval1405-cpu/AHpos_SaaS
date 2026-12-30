from datetime import timedelta
from decimal import Decimal
import secrets
import threading

from django.core.cache import cache
from django.db import IntegrityError, models, transaction
from django.utils import timezone

from apps.core.i18n import DEFAULT_ALLOWED_LANGUAGES, LANGUAGE_MAP, SUPPORTED_LANGUAGES
from apps.core.models import TenantModel

PLANS_CATALOG_CACHE_KEY = "ahpos:subscription_plans:active:v1"
PLANS_CATALOG_TTL = 3600
_PLAN_INIT_LOCK = threading.Lock()


def _gen_token():
    return secrets.token_hex(24)


class ShopSettings(models.Model):
    class Theme(models.TextChoices):
        LIGHT = "light", "Light"
        DARK = "dark", "Dark"
        SYSTEM = "system", "System"

    class DateFormat(models.TextChoices):
        DMY_DASH = "d-m-Y", "DD-MM-YYYY (15-12-2026)"
        DMY_TEXT = "d M Y", "DD Mon YYYY (15 Dec 2026)"
        MDY_SLASH = "m/d/Y", "MM/DD/YYYY (12/15/2026)"
        YMD_ISO = "Y-m-d", "YYYY-MM-DD (2026-12-15)"

    class NumberFormat(models.TextChoices):
        INDIAN = "en-IN", "1,00,000.00 (Indian)"
        INTL = "en-US", "100,000.00 (International)"
        PLAIN = "plain", "100000.00 (No separator)"

    class LandingPage(models.TextChoices):
        DASHBOARD = "dashboard", "Dashboard"
        POS = "pos", "POS Terminal"
        PRODUCTS = "products", "Products"
        SALES = "sales", "Sales"
        REPORTS = "reports", "Reports"

    shop = models.OneToOneField("tenants.Shop", on_delete=models.CASCADE, related_name="settings")

    # General preferences
    language = models.CharField(max_length=16, default="en", choices=SUPPORTED_LANGUAGES)
    allowed_languages = models.JSONField(default=list, blank=True)
    time_zone = models.CharField(max_length=64, default="Asia/Kolkata")
    date_format = models.CharField(max_length=16, choices=DateFormat.choices, default=DateFormat.DMY_TEXT)
    currency_code = models.CharField(max_length=10, default="INR", choices=[("INR", "INR (₹)"), ("USD", "USD ($)"), ("EUR", "EUR (€)"), ("GBP", "GBP (£)")])
    currency_symbol = models.CharField(max_length=5, default="₹")
    number_format = models.CharField(max_length=16, choices=NumberFormat.choices, default=NumberFormat.INDIAN)
    default_landing_page = models.CharField(max_length=24, choices=LandingPage.choices, default=LandingPage.DASHBOARD)
    theme = models.CharField(max_length=10, choices=Theme.choices, default=Theme.LIGHT)

    # Notifications
    notify_low_stock = models.BooleanField(default=True)
    notify_new_order = models.BooleanField(default=True)
    notify_daily_summary = models.BooleanField(default=False)
    notify_payment = models.BooleanField(default=True)
    notify_subscription = models.BooleanField(default=True)
    notify_email = models.BooleanField(default=True)
    notify_in_app = models.BooleanField(default=True)

    # Integrations
    woo_enabled = models.BooleanField(default=False)
    woo_store_url = models.URLField(blank=True)
    woo_consumer_key = models.CharField(max_length=150, blank=True)
    woo_consumer_secret = models.CharField(max_length=150, blank=True)
    payment_gateway = models.CharField(
        max_length=20,
        default="none",
        choices=[("none", "Disabled"), ("razorpay", "Razorpay"), ("stripe", "Stripe")],
    )
    payment_gateway_key = models.CharField(max_length=150, blank=True)
    whatsapp_enabled = models.BooleanField(default=False)
    whatsapp_business_phone = models.CharField(max_length=25, blank=True)
    wa_delivery_mode = models.CharField(
        max_length=20,
        default="web_direct",
        choices=[
            ("web_direct", "WhatsApp Web Direct (Skip Landing Page)"),
            ("desktop_app", "WhatsApp Desktop App (whatsapp://)"),
            ("cloud_api", "Direct Background Send (Meta WhatsApp Cloud API)"),
            ("wa_me", "Standard wa.me Link"),
        ],
    )
    wa_cloud_phone_id = models.CharField(max_length=60, blank=True)
    wa_cloud_access_token = models.CharField(max_length=300, blank=True)
    email_from_name = models.CharField(max_length=100, blank=True)
    email_from_address = models.EmailField(blank=True)
    api_key = models.CharField(max_length=64, default=_gen_token)
    webhook_url = models.URLField(blank=True)
    webhook_secret = models.CharField(max_length=64, default=_gen_token)

    # Privacy & Client-Approved Support Governance
    support_access_enabled = models.BooleanField(default=False)
    support_access_code = models.CharField(max_length=16, blank=True)
    support_access_expires_at = models.DateTimeField(null=True, blank=True)
    support_allow_financials = models.BooleanField(default=False)
    support_notify_email = models.BooleanField(default=True)

    updated_at = models.DateTimeField(auto_now=True)

    @classmethod
    def for_shop(cls, shop):
        obj, _ = cls.objects.get_or_create(shop=shop)
        return obj

    def is_support_access_active(self) -> bool:
        if not self.support_access_enabled:
            return False
        if self.support_access_expires_at and self.support_access_expires_at <= timezone.now():
            return False
        return True

    def grant_support_access(self, *, hours: int = 24, allow_financials: bool = False) -> str:
        code = f"SUP-{secrets.token_hex(3).upper()}"
        self.support_access_enabled = True
        self.support_access_code = code
        self.support_access_expires_at = timezone.now() + timedelta(hours=max(1, min(int(hours), 168)))
        self.support_allow_financials = bool(allow_financials)
        self.save(
            update_fields=[
                "support_access_enabled",
                "support_access_code",
                "support_access_expires_at",
                "support_allow_financials",
            ]
        )
        return code

    def revoke_support_access(self):
        self.support_access_enabled = False
        self.support_access_code = ""
        self.support_access_expires_at = None
        self.support_allow_financials = False
        self.save(
            update_fields=[
                "support_access_enabled",
                "support_access_code",
                "support_access_expires_at",
                "support_allow_financials",
            ]
        )

    def is_all_languages_enabled(self) -> bool:
        return isinstance(self.allowed_languages, list) and "*" in self.allowed_languages

    def get_allowed_language_codes(self) -> list[str]:
        if self.is_all_languages_enabled():
            return [code for code, _ in SUPPORTED_LANGUAGES]
        raw = self.allowed_languages if isinstance(self.allowed_languages, list) and self.allowed_languages else list(DEFAULT_ALLOWED_LANGUAGES)
        codes = [c for c in raw if c in LANGUAGE_MAP]
        if "en" not in codes:
            codes.insert(0, "en")
        if self.language in LANGUAGE_MAP and self.language not in codes:
            codes.append(self.language)
        return codes

    def get_allowed_language_choices(self) -> list[tuple[str, str]]:
        if self.is_all_languages_enabled():
            return list(SUPPORTED_LANGUAGES)
        allowed = set(self.get_allowed_language_codes())
        return [(code, label) for code, label in SUPPORTED_LANGUAGES if code in allowed]


class UserSession(models.Model):
    user = models.ForeignKey("accounts.User", on_delete=models.CASCADE, related_name="tracked_sessions")
    session_key = models.CharField(max_length=40, unique=True)
    ip_address = models.CharField(max_length=45, blank=True)
    user_agent = models.CharField(max_length=255, blank=True)
    device_label = models.CharField(max_length=100, blank=True)
    last_seen = models.DateTimeField(auto_now=True)
    created_at = models.DateTimeField(auto_now_add=True)


class LoginHistory(models.Model):
    shop = models.ForeignKey("tenants.Shop", null=True, blank=True, on_delete=models.CASCADE)
    user = models.ForeignKey("accounts.User", null=True, blank=True, on_delete=models.SET_NULL, related_name="login_history")
    username = models.CharField(max_length=150)
    ip_address = models.CharField(max_length=45, blank=True)
    user_agent = models.CharField(max_length=255, blank=True)
    status = models.CharField(max_length=20, default="success")  # success / failed / 2fa_failed / logout
    note = models.CharField(max_length=200, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-id"]


class SubscriptionPlan(models.Model):
    code = models.SlugField(unique=True)
    name = models.CharField(max_length=60)
    monthly_price = models.DecimalField(max_digits=10, decimal_places=2)
    yearly_price = models.DecimalField(max_digits=10, decimal_places=2)
    trial_days = models.PositiveIntegerField(default=14)
    max_users = models.PositiveIntegerField(default=3)
    max_products = models.PositiveIntegerField(default=200)
    max_stores = models.PositiveIntegerField(default=1)
    entitlements = models.JSONField(default=dict, blank=True)
    features = models.JSONField(default=list, blank=True)
    sort_order = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["sort_order", "monthly_price"]

    def __str__(self):
        return self.name

    @classmethod
    def invalidate_catalog_cache(cls):
        cache.delete(PLANS_CATALOG_CACHE_KEY)

    @classmethod
    def get_active_catalog(cls) -> list:
        cached = cache.get(PLANS_CATALOG_CACHE_KEY)
        if cached is not None:
            return cached
        with _PLAN_INIT_LOCK:
            cached = cache.get(PLANS_CATALOG_CACHE_KEY)
            if cached is not None:
                return cached
            plans = list(cls.objects.filter(is_active=True).order_by("sort_order", "monthly_price"))
            if not plans:
                plans = list(cls.ensure_defaults().order_by("sort_order", "monthly_price"))
            cache.set(PLANS_CATALOG_CACHE_KEY, plans, timeout=PLANS_CATALOG_TTL)
            return plans

    @classmethod
    def ensure_defaults(cls):
        defaults = [
            {
                "code": "starter",
                "name": "Starter",
                "monthly_price": Decimal("0.00"),
                "yearly_price": Decimal("0.00"),
                "max_users": 3,
                "max_products": 250,
                "max_stores": 1,
                "entitlements": {
                    "multi_store": False,
                    "advanced_inventory": False,
                    "advanced_customization": False,
                    "custom_integrations": False,
                    "barcode_bulk": False,
                    "barcode_pdf": False,
                    "barcode_templates": False,
                    "cash_audit": False,
                    "cash_reopen": False,
                    "advanced_filters": False,
                    "product_bulk_ops": False,
                    "advanced_import_export": False,
                    "product_pdf_export": False,
                    "product_activity": False,
                    "product_duplicate_finder": False,
                    "product_merge": False,
                    "product_maintenance": False,
                    "inventory_valuation": False,
                    "product_purge": False,
                },
                "features": ["1 store location", "Up to 3 staff users", "Up to 250 products", "POS & GST billing"],
                "sort_order": 1,
            },
            {
                "code": "growth",
                "name": "Growth",
                "monthly_price": Decimal("999.00"),
                "yearly_price": Decimal("9990.00"),
                "max_users": 15,
                "max_products": 5000,
                "max_stores": 3,
                "entitlements": {
                    "multi_store": True,
                    "advanced_inventory": True,
                    "advanced_customization": False,
                    "custom_integrations": False,
                    "barcode_bulk": True,
                    "barcode_pdf": True,
                    "barcode_templates": False,
                    "cash_audit": False,
                    "cash_reopen": False,
                    "advanced_filters": True,
                    "product_bulk_ops": True,
                    "advanced_import_export": True,
                    "product_pdf_export": True,
                    "product_activity": True,
                    "product_duplicate_finder": True,
                    "product_merge": False,
                    "product_maintenance": False,
                    "inventory_valuation": False,
                    "product_purge": False,
                },
                "features": ["Up to 3 stores", "Up to 15 staff users", "Advanced inventory controls", "All 31 analytics reports", "CSV & JSON backups"],
                "sort_order": 2,
            },
            {
                "code": "pro",
                "name": "Pro",
                "monthly_price": Decimal("2499.00"),
                "yearly_price": Decimal("24990.00"),
                "max_users": 100,
                "max_products": 50000,
                "max_stores": 25,
                "entitlements": {
                    "multi_store": True,
                    "advanced_inventory": True,
                    "advanced_customization": True,
                    "custom_integrations": True,
                    "barcode_bulk": True,
                    "barcode_pdf": True,
                    "barcode_templates": True,
                    "cash_audit": True,
                    "cash_reopen": True,
                    "advanced_filters": True,
                    "product_bulk_ops": True,
                    "advanced_import_export": True,
                    "product_pdf_export": True,
                    "product_activity": True,
                    "product_duplicate_finder": True,
                    "product_merge": True,
                    "product_maintenance": True,
                    "inventory_valuation": True,
                    "product_purge": True,
                },
                "features": ["Up to 25 stores", "Up to 100 staff users", "Advanced store customization", "WooCommerce & Webhooks", "2FA & Audit logs"],
                "sort_order": 3,
            },
        ]
        with _PLAN_INIT_LOCK:
            codes = [spec["code"] for spec in defaults]
            existing_map = {p.code: p for p in cls.objects.filter(code__in=codes)}
            for spec in defaults:
                obj = existing_map.get(spec["code"])
                if obj is None:
                    try:
                        with transaction.atomic():
                            obj, _ = cls.objects.get_or_create(code=spec["code"], defaults=spec)
                    except IntegrityError:
                        obj = cls.objects.get(code=spec["code"])
                else:
                    merged = {**spec["entitlements"], **(obj.entitlements or {})}
                    if merged != (obj.entitlements or {}):
                        obj.max_stores = spec["max_stores"]
                        obj.entitlements = merged
                        obj.save(update_fields=["max_stores", "entitlements"])
        active_qs = cls.objects.filter(is_active=True)
        cache.set(PLANS_CATALOG_CACHE_KEY, list(active_qs.order_by("sort_order", "monthly_price")), timeout=PLANS_CATALOG_TTL)
        return active_qs


class ShopSubscription(models.Model):
    class Cycle(models.TextChoices):
        MONTHLY = "monthly", "Monthly"
        YEARLY = "yearly", "Yearly"

    class Status(models.TextChoices):
        TRIALING = "trialing", "Trialing"
        ACTIVE = "active", "Active"
        PAST_DUE = "past_due", "Past Due"
        SUSPENDED = "suspended", "Suspended"
        CANCELED = "canceled", "Canceled"

    shop = models.OneToOneField("tenants.Shop", on_delete=models.CASCADE, related_name="subscription")
    plan = models.ForeignKey(SubscriptionPlan, on_delete=models.PROTECT)
    billing_cycle = models.CharField(max_length=10, choices=Cycle.choices, default=Cycle.MONTHLY)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.ACTIVE)
    trial_ends_at = models.DateField(null=True, blank=True)
    custom_monthly_price = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    discount_pct = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal("0.00"))
    started_at = models.DateTimeField(default=timezone.now)
    renews_at = models.DateField(null=True, blank=True)
    canceled_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    @classmethod
    def for_shop(cls, shop):
        existing = cls.objects.filter(shop=shop).select_related("plan").first()
        if existing:
            return existing
        starter = SubscriptionPlan.objects.order_by("sort_order").first()
        if starter is None:
            SubscriptionPlan.ensure_defaults()
            starter = SubscriptionPlan.objects.order_by("sort_order").first()
        with transaction.atomic():
            sub, _ = cls.objects.get_or_create(
                shop=shop,
                defaults={
                    "plan": starter,
                    "status": cls.Status.ACTIVE,
                    "renews_at": timezone.localdate() + timedelta(days=30),
                },
            )
        return cls.objects.select_related("plan").get(pk=sub.pk)


class BillingInvoice(TenantModel):
    subscription = models.ForeignKey(ShopSubscription, on_delete=models.CASCADE, related_name="invoices")
    invoice_no = models.CharField(max_length=32)
    plan_name = models.CharField(max_length=60)
    billing_cycle = models.CharField(max_length=10)
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    discount_amount = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"))
    refunded_amount = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"))
    currency = models.CharField(max_length=10, default="INR")
    payment_ref = models.CharField(max_length=100, blank=True)
    status = models.CharField(max_length=20, default="recorded")  # recorded / paid / pending / failed / refunded / free
    issued_at = models.DateField(default=timezone.localdate)

    class Meta:
        ordering = ["-id"]


class BackupExportLog(TenantModel):
    user = models.ForeignKey("accounts.User", null=True, on_delete=models.SET_NULL)
    kind = models.CharField(max_length=40)
    record_count = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["-id"]


class SupportTicket(TenantModel):
    class Kind(models.TextChoices):
        SUPPORT = "support", "Contact Support"
        BUG = "bug", "Report a Problem"
        FEEDBACK = "feedback", "Feedback"

    user = models.ForeignKey("accounts.User", null=True, on_delete=models.SET_NULL)
    kind = models.CharField(max_length=15, choices=Kind.choices, default=Kind.SUPPORT)
    subject = models.CharField(max_length=150)
    message = models.TextField()
    status = models.CharField(max_length=20, default="open")

    class Meta:
        ordering = ["-id"]


class StoreSettings(models.Model):
    """Per-store operational configuration across all 11 store setting categories."""

    store = models.OneToOneField("tenants.Store", on_delete=models.CASCADE, related_name="settings")

    # B. Tax & GST Settings
    gst_enabled = models.BooleanField(default=True)
    gst_registration_type = models.CharField(
        max_length=20,
        default="regular",
        choices=[("regular", "Regular"), ("composition", "Composition"), ("unregistered", "Unregistered")],
    )
    tax_calc_mode = models.CharField(
        max_length=15,
        default="inclusive",
        choices=[("inclusive", "Tax Inclusive"), ("exclusive", "Tax Exclusive")],
    )
    tax_scope = models.CharField(
        max_length=10,
        default="intra",
        choices=[("intra", "Intra-State (CGST + SGST)"), ("inter", "Inter-State (IGST)"), ("ut", "Union Territory (CGST + UTGST)")],
    )
    default_gst_rate = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal("18.00"))
    cgst_rate = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal("9.00"))
    sgst_rate = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal("9.00"))
    igst_rate = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal("18.00"))
    utgst_rate = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal("9.00"))
    hsn_required = models.BooleanField(default=False)
    product_level_tax = models.BooleanField(default=True)
    legal_name = models.CharField(max_length=150, blank=True)
    trade_name = models.CharField(max_length=150, blank=True)
    pan_number = models.CharField(max_length=10, blank=True)
    state_code = models.CharField(max_length=2, blank=True)
    gst_registration_date = models.DateField(null=True, blank=True)
    default_place_of_supply = models.CharField(max_length=2, blank=True)
    default_gst_invoice_format = models.CharField(
        max_length=15,
        default="a4",
        choices=[("a4", "A4 Tax Invoice"), ("80mm", "80mm Thermal GST"), ("58mm", "58mm Thermal GST")],
    )
    enable_reverse_charge = models.BooleanField(default=False)
    composition_rate = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal("1.00"))

    # C. Invoice Settings
    invoice_prefix = models.CharField(max_length=12, default="INV")
    invoice_format = models.CharField(
        max_length=30,
        default="{prefix}/{fy}/{num}",
        choices=[
            ("{prefix}/{fy}/{num}", "INV/26-27/0001"),
            ("{prefix}-{num}", "INV-0001"),
            ("{prefix}/{store}/{num}", "INV/MAIN/0001"),
        ],
    )
    auto_invoice_numbering = models.BooleanField(default=True)
    invoice_starting_no = models.PositiveIntegerField(default=1)
    invoice_header = models.CharField(max_length=200, blank=True)
    invoice_footer = models.CharField(max_length=250, blank=True, default="Thank you for your business!")
    invoice_terms = models.TextField(blank=True, default="Goods once sold will not be taken back without receipt.")
    inv_show_logo = models.BooleanField(default=True)
    inv_show_gstin = models.BooleanField(default=True)
    inv_show_customer = models.BooleanField(default=True)
    inv_show_hsn = models.BooleanField(default=True)
    inv_show_tax_breakdown = models.BooleanField(default=True)
    inv_show_discount = models.BooleanField(default=True)
    inv_show_payment = models.BooleanField(default=True)

    # D. Receipt & Printing Settings
    receipt_width = models.CharField(
        max_length=10, default="80mm", choices=[("58mm", "58mm Thermal"), ("80mm", "80mm Thermal"), ("A4", "A4 Full Page")]
    )
    rcpt_show_logo = models.BooleanField(default=True)
    rcpt_show_name = models.BooleanField(default=True)
    rcpt_show_address = models.BooleanField(default=True)
    rcpt_show_phone = models.BooleanField(default=True)
    rcpt_show_gstin = models.BooleanField(default=True)
    receipt_header = models.CharField(max_length=200, blank=True)
    receipt_footer = models.CharField(max_length=200, blank=True)
    receipt_thank_you = models.CharField(max_length=150, default="Thank you! Visit again.")
    rcpt_show_barcode = models.BooleanField(default=True)
    rcpt_show_qr = models.BooleanField(default=False)
    rcpt_show_cashier = models.BooleanField(default=True)
    rcpt_show_customer = models.BooleanField(default=True)
    rcpt_show_sku = models.BooleanField(default=False)
    rcpt_show_discount = models.BooleanField(default=True)
    rcpt_show_tax = models.BooleanField(default=True)
    rcpt_show_payment = models.BooleanField(default=True)
    rcpt_show_change = models.BooleanField(default=True)
    default_printer = models.CharField(max_length=100, blank=True)

    # E. Payment Settings
    pay_cash = models.BooleanField(default=True)
    pay_upi = models.BooleanField(default=True)
    pay_card = models.BooleanField(default=True)
    pay_cheque = models.BooleanField(default=True)
    pay_bank_transfer = models.BooleanField(default=False)
    pay_wallet = models.BooleanField(default=False)
    pay_credit = models.BooleanField(default=False)
    pay_other = models.BooleanField(default=False)
    default_payment_method = models.CharField(
        max_length=20,
        default="cash",
        choices=[
            ("cash", "Cash"), ("upi", "UPI"), ("card", "Card"), ("cheque", "Cheque"),
            ("bank_transfer", "Bank Transfer"), ("wallet", "Wallet"), ("credit", "Credit / Pay Later"), ("other", "Other"),
        ],
    )
    allow_split_payments = models.BooleanField(default=True)
    allow_partial_payments = models.BooleanField(default=False)
    enable_customer_credit = models.BooleanField(default=False)
    payment_instructions = models.TextField(blank=True)

    # F. Inventory Settings
    stock_management_enabled = models.BooleanField(default=True)
    allow_negative_stock = models.BooleanField(default=False)
    low_stock_threshold = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("5.00"))
    default_stock_unit = models.CharField(max_length=20, default="pcs", choices=[("pcs", "Pieces"), ("kg", "Kilograms"), ("ltr", "Litres"), ("box", "Box")])
    enable_expiry_tracking = models.BooleanField(default=False)
    enable_batch_tracking = models.BooleanField(default=False)
    enable_serial_tracking = models.BooleanField(default=False)
    enable_barcode_scanning = models.BooleanField(default=True)
    default_barcode_type = models.CharField(
        max_length=15,
        default="ean13",
        choices=[("code128", "Code 128"), ("ean13", "EAN-13"), ("ean8", "EAN-8"), ("upc_a", "UPC-A"), ("qr", "QR Code")],
    )
    default_label_size = models.CharField(
        max_length=15,
        default="50x30",
        choices=[
            ("25x15", "25mm × 15mm"), ("38x25", "38mm × 25mm"), ("50x25", "50mm × 25mm"),
            ("50x30", "50mm × 30mm"), ("60x40", "60mm × 40mm"), ("75x50", "75mm × 50mm"), ("custom", "Custom"),
        ],
    )
    label_config = models.JSONField(default=dict, blank=True)
    enable_stock_alerts = models.BooleanField(default=True)
    enable_stock_adjustments = models.BooleanField(default=True)
    require_adjustment_approval = models.BooleanField(default=False)
    stock_valuation_method = models.CharField(
        max_length=20,
        default="weighted_avg",
        choices=[("fifo", "FIFO"), ("weighted_avg", "Weighted Average"), ("lifo", "LIFO")],
    )

    # G. Product Settings
    default_product_type = models.CharField(
        max_length=20, default="physical", choices=[("physical", "Physical"), ("service", "Service"), ("digital", "Digital")]
    )
    enable_variants = models.BooleanField(default=False)
    enable_size_color_variants = models.BooleanField(default=False)
    enable_sku = models.BooleanField(default=True)
    enable_barcode = models.BooleanField(default=True)
    enable_product_images = models.BooleanField(default=True)
    enable_multi_images = models.BooleanField(default=False)
    enable_categories = models.BooleanField(default=True)
    enable_brands = models.BooleanField(default=False)
    enable_units = models.BooleanField(default=True)
    enable_product_discounts = models.BooleanField(default=True)
    enable_product_gst = models.BooleanField(default=True)
    enable_wholesale_pricing = models.BooleanField(default=False)

    # H. Customer Settings
    enable_customer_management = models.BooleanField(default=True)
    enable_guest_checkout = models.BooleanField(default=True)
    require_customer_name = models.BooleanField(default=False)
    require_customer_phone = models.BooleanField(default=False)
    enable_customer_gstin = models.BooleanField(default=True)
    enable_customer_credit_limit = models.BooleanField(default=False)
    enable_loyalty_points = models.BooleanField(default=False)
    loyalty_earn_per_100 = models.PositiveIntegerField(default=1)
    loyalty_point_value = models.DecimalField(max_digits=6, decimal_places=2, default=Decimal("1.00"))
    enable_customer_history = models.BooleanField(default=True)
    enable_customer_groups = models.BooleanField(default=False)

    # I. Sales Settings
    enable_discounts = models.BooleanField(default=True)
    allow_custom_discounts = models.BooleanField(default=True)
    max_discount_pct = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal("100.00"))
    require_discount_approval = models.BooleanField(default=False)
    allow_sale_cancellation = models.BooleanField(default=True)
    require_cancel_reason = models.BooleanField(default=False)
    enable_sales_returns = models.BooleanField(default=True)
    enable_exchanges = models.BooleanField(default=False)
    enable_quotations = models.BooleanField(default=False)
    enable_hold_resume = models.BooleanField(default=True)
    enable_cashier_tracking = models.BooleanField(default=True)
    enable_customer_selection = models.BooleanField(default=True)
    auto_print_receipt = models.BooleanField(default=False)
    enable_cash_drawer = models.BooleanField(default=True)

    # J. Cash Management
    enable_opening_cash = models.BooleanField(default=True)
    require_opening_cash = models.BooleanField(default=False)
    enable_cash_in = models.BooleanField(default=True)
    enable_cash_out = models.BooleanField(default=True)
    require_cash_out_reason = models.BooleanField(default=True)
    enable_closing_reconciliation = models.BooleanField(default=True)
    enable_cash_difference = models.BooleanField(default=True)
    require_eod_closing = models.BooleanField(default=False)
    enable_cashier_cash_reports = models.BooleanField(default=True)
    allow_multiple_open_shifts = models.BooleanField(default=False)
    custom_denominations = models.JSONField(default=list, blank=True)

    # K. Store Timings
    opening_time = models.TimeField(default="09:00")
    closing_time = models.TimeField(default="21:00")
    working_days = models.JSONField(default=list, blank=True)
    weekly_holidays = models.JSONField(default=list, blank=True)
    special_holidays = models.TextField(blank=True)
    store_timezone = models.CharField(max_length=64, default="Asia/Kolkata")

    # L. Customization
    display_name = models.CharField(max_length=150, blank=True)
    pos_theme = models.CharField(
        max_length=15, default="light", choices=[("light", "Light"), ("dark", "Dark"), ("compact", "Compact")]
    )
    primary_color = models.CharField(max_length=7, default="#4f46e5")
    secondary_color = models.CharField(max_length=7, default="#141a3a")
    dashboard_show_chart = models.BooleanField(default=True)
    dashboard_show_top_products = models.BooleanField(default=True)
    default_pos_layout = models.CharField(
        max_length=15, default="keypad", choices=[("keypad", "Keypad + Table"), ("grid", "Product Grid")]
    )
    default_product_view = models.CharField(
        max_length=10, default="list", choices=[("list", "List"), ("grid", "Grid")]
    )

    updated_at = models.DateTimeField(auto_now=True)

    @classmethod
    def for_store(cls, store):
        obj, created = cls.objects.get_or_create(
            store=store,
            defaults={
                "working_days": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat"],
                "weekly_holidays": ["Sun"],
                "display_name": "",
            },
        )
        return obj

    def enabled_payment_modes(self) -> list[str]:
        mapping = (
            ("cash", self.pay_cash),
            ("upi", self.pay_upi),
            ("card", self.pay_card),
            ("cheque", self.pay_cheque),
            ("bank_transfer", self.pay_bank_transfer),
            ("wallet", self.pay_wallet),
            ("credit", self.pay_credit),
            ("other", self.pay_other),
        )
        return [mode for mode, enabled in mapping if enabled]


class DocumentCustomization(TenantModel):
    """Per-tenant (with optional branch override) document & message customization."""

    store = models.ForeignKey(
        "tenants.Store",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="document_customizations",
    )
    enable_receipt_customization = models.BooleanField(default=True)
    enable_invoice_customization = models.BooleanField(default=True)
    enable_quotation_customization = models.BooleanField(default=True)
    enable_whatsapp_customization = models.BooleanField(default=True)

    custom_logo = models.FileField(upload_to="document_logos/", blank=True)
    branding_config = models.JSONField(default=dict, blank=True)
    receipt_config = models.JSONField(default=dict, blank=True)
    invoice_config = models.JSONField(default=dict, blank=True)
    quotation_config = models.JSONField(default=dict, blank=True)

    updated_by = models.ForeignKey(
        "accounts.User",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="doc_customization_updates",
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["shop", "store"],
                condition=models.Q(store__isnull=False),
                name="unique_doc_custom_per_store",
            ),
            models.UniqueConstraint(
                fields=["shop"],
                condition=models.Q(store__isnull=True),
                name="unique_doc_custom_shop_default",
            ),
        ]

    def __str__(self):
        scope = self.store.name if self.store else "Business Default"
        return f"{self.shop.name} · {scope}"


class DocumentTemplate(TenantModel):
    """Saved reusable receipt, GST invoice, or quotation template per tenant/branch."""

    class DocType(models.TextChoices):
        RECEIPT = "receipt", "Bill Receipt"
        INVOICE = "invoice", "GST Invoice"
        QUOTATION = "quotation", "Quotation"

    store = models.ForeignKey(
        "tenants.Store",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="document_templates",
    )
    doc_type = models.CharField(max_length=20, choices=DocType.choices, db_index=True)
    name = models.CharField(max_length=100)
    preset_key = models.CharField(max_length=40, blank=True)
    config = models.JSONField(default=dict, blank=True)
    is_default = models.BooleanField(default=False)
    is_system = models.BooleanField(default=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["doc_type", "-is_default", "name", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["shop", "store", "doc_type", "name"],
                condition=models.Q(store__isnull=False),
                name="unique_doc_tpl_per_store",
            ),
            models.UniqueConstraint(
                fields=["shop", "doc_type", "name"],
                condition=models.Q(store__isnull=True),
                name="unique_doc_tpl_per_shop",
            ),
        ]

    def __str__(self):
        return f"{self.get_doc_type_display()}: {self.name}"


class WhatsAppMessageTemplate(TenantModel):
    """Customizable WhatsApp message templates per category and tenant/branch."""

    class Category(models.TextChoices):
        SALES_BILL = "sales_bill", "Sales Bill Message"
        INVOICE_SHARE = "invoice_share", "Invoice Sharing Message"
        ORDER_CONFIRM = "order_confirm", "Order Confirmation"
        ORDER_READY = "order_ready", "Order Ready for Pickup"
        ORDER_DISPATCHED = "order_dispatched", "Order Dispatched"
        PAYMENT_RECEIVED = "payment_received", "Payment Received"
        PAYMENT_PENDING = "payment_pending", "Payment Pending Reminder"
        DUE_REMINDER = "due_reminder", "Customer Outstanding Balance Reminder"
        PURCHASE_ORDER = "purchase_order", "Purchase Order Notification"
        CUSTOMER_GREETING = "customer_greeting", "Birthday / Customer Greeting"
        PROMO_MESSAGE = "promo_message", "Custom Promotional Message"

    class TriggerMode(models.TextChoices):
        MANUAL = "manual", "Manual Click-to-Send"
        AUTO_PROMPT = "auto_prompt", "Auto Prompt After Action"
        BOTH = "both", "Auto Prompt & Manual"

    store = models.ForeignKey(
        "tenants.Store",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="whatsapp_templates",
    )
    category = models.CharField(max_length=32, choices=Category.choices, db_index=True)
    title = models.CharField(max_length=100)
    body = models.TextField()
    is_enabled = models.BooleanField(default=True)
    trigger_mode = models.CharField(
        max_length=20,
        choices=TriggerMode.choices,
        default=TriggerMode.MANUAL,
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["category", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["shop", "store", "category"],
                condition=models.Q(store__isnull=False),
                name="unique_wa_tpl_per_store_cat",
            ),
            models.UniqueConstraint(
                fields=["shop", "category"],
                condition=models.Q(store__isnull=True),
                name="unique_wa_tpl_shop_cat",
            ),
        ]

    def __str__(self):
        return f"{self.get_category_display()} ({self.shop.name})"

