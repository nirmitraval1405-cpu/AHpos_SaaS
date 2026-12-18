from decimal import Decimal
import secrets

from django.db import models
from django.utils import timezone


def _gen_imp_token() -> str:
    return secrets.token_hex(24)


class SubscriptionOverride(models.Model):
    shop = models.ForeignKey("tenants.Shop", on_delete=models.CASCADE, related_name="plan_overrides")
    subscription = models.ForeignKey(
        "settings_app.ShopSubscription", on_delete=models.CASCADE, related_name="overrides"
    )
    original_plan = models.ForeignKey(
        "settings_app.SubscriptionPlan", on_delete=models.PROTECT, related_name="+"
    )
    override_plan = models.ForeignKey(
        "settings_app.SubscriptionPlan", null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )
    extra_users = models.PositiveIntegerField(default=0)
    extra_products = models.PositiveIntegerField(default=0)
    extra_stores = models.PositiveIntegerField(default=0)
    feature_overrides = models.JSONField(default=dict, blank=True)
    custom_price = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    discount_pct = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal("0.00"))
    reason = models.CharField(max_length=255)
    created_by = models.ForeignKey("accounts.User", null=True, on_delete=models.SET_NULL, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    is_active = models.BooleanField(default=True, db_index=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    revoked_by = models.ForeignKey(
        "accounts.User", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [models.Index(fields=["shop", "is_active", "expires_at"])]

    @classmethod
    def active_for_shop(cls, shop):
        now = timezone.now()
        return (
            cls.objects.filter(shop=shop, is_active=True)
            .filter(models.Q(expires_at__isnull=True) | models.Q(expires_at__gt=now))
            .select_related("override_plan", "original_plan")
            .first()
        )


class ImpersonationSession(models.Model):
    operator = models.ForeignKey(
        "accounts.User", on_delete=models.CASCADE, related_name="impersonations_started"
    )
    shop = models.ForeignKey("tenants.Shop", on_delete=models.CASCADE, related_name="impersonation_sessions")
    target_user = models.ForeignKey("accounts.User", null=True, on_delete=models.SET_NULL, related_name="+")
    reason = models.CharField(max_length=255)
    allow_write = models.BooleanField(default=False)
    token = models.CharField(max_length=64, unique=True, default=_gen_imp_token)
    started_at = models.DateTimeField(auto_now_add=True, db_index=True)
    expires_at = models.DateTimeField()
    ended_at = models.DateTimeField(null=True, blank=True)
    ip_address = models.CharField(max_length=45, blank=True)
    actions_log = models.JSONField(default=list, blank=True)

    class Meta:
        ordering = ["-started_at", "-id"]
        indexes = [models.Index(fields=["operator", "ended_at"]), models.Index(fields=["shop", "started_at"])]

    @property
    def is_currently_active(self) -> bool:
        return self.ended_at is None and self.expires_at > timezone.now()


class PlatformErrorLog(models.Model):
    class Severity(models.TextChoices):
        CRITICAL = "critical", "Critical"
        HIGH = "high", "High"
        MEDIUM = "medium", "Medium"
        LOW = "low", "Low"

    error_id = models.CharField(max_length=32, unique=True)
    shop = models.ForeignKey(
        "tenants.Shop", null=True, blank=True, on_delete=models.SET_NULL, related_name="error_logs"
    )
    user = models.ForeignKey("accounts.User", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    error_type = models.CharField(max_length=120, db_index=True)
    message = models.TextField()
    traceback_text = models.TextField(blank=True)
    request_url = models.CharField(max_length=500, blank=True)
    http_method = models.CharField(max_length=10, blank=True)
    status_code = models.PositiveSmallIntegerField(default=500, db_index=True)
    severity = models.CharField(max_length=12, choices=Severity.choices, default=Severity.HIGH, db_index=True)
    is_resolved = models.BooleanField(default=False, db_index=True)
    resolved_by = models.ForeignKey(
        "accounts.User", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    resolved_at = models.DateTimeField(null=True, blank=True)
    internal_notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [models.Index(fields=["severity", "is_resolved", "created_at"])]


class WebhookEventLog(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        SUCCESS = "success", "Success"
        FAILED = "failed", "Failed"
        RETRYING = "retrying", "Retrying"

    event_id = models.CharField(max_length=64, unique=True)
    idempotency_key = models.CharField(max_length=100, blank=True, db_index=True)
    shop = models.ForeignKey(
        "tenants.Shop", null=True, blank=True, on_delete=models.SET_NULL, related_name="webhook_events"
    )
    provider = models.CharField(max_length=40, db_index=True, default="custom")
    event_type = models.CharField(max_length=80, db_index=True)
    payload = models.JSONField(default=dict, blank=True)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING, db_index=True)
    response_status = models.PositiveSmallIntegerField(null=True, blank=True)
    retry_count = models.PositiveIntegerField(default=0)
    error_message = models.TextField(blank=True)
    history = models.JSONField(default=list, blank=True)
    received_at = models.DateTimeField(auto_now_add=True, db_index=True)
    processed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-received_at", "-id"]
        indexes = [models.Index(fields=["provider", "status", "received_at"])]


class PlatformAuditLog(models.Model):
    admin_user = models.ForeignKey(
        "accounts.User", null=True, on_delete=models.SET_NULL, related_name="platform_audit_logs"
    )
    action = models.CharField(max_length=80, db_index=True)
    target_type = models.CharField(max_length=60, db_index=True)
    target_id = models.CharField(max_length=64, blank=True)
    target_label = models.CharField(max_length=200, blank=True)
    before_data = models.JSONField(default=dict, blank=True)
    after_data = models.JSONField(default=dict, blank=True)
    reason = models.TextField(blank=True)
    ip_address = models.CharField(max_length=45, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [models.Index(fields=["target_type", "target_id", "created_at"])]


class PlatformConfig(models.Model):
    platform_name = models.CharField(max_length=120, default="AH POS SaaS")
    support_email = models.EmailField(default="support@ahpos.local")
    default_trial_days = models.PositiveIntegerField(default=14)
    default_currency = models.CharField(max_length=10, default="INR")
    log_retention_days = models.PositiveIntegerField(default=90)
    impersonation_timeout_minutes = models.PositiveIntegerField(default=30)
    allow_impersonation_writes = models.BooleanField(default=False)
    maintenance_mode = models.BooleanField(default=False)
    updated_at = models.DateTimeField(auto_now=True)

    @classmethod
    def get_solo(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj
