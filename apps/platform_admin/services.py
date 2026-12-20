from datetime import date, timedelta
from decimal import Decimal
import json
import secrets
import traceback
from urllib import error as urlerror, request as urlrequest

from django.conf import settings
from django.contrib.auth import login
from django.core.mail import send_mail
from django.db import transaction
from django.db.models import Count, Q, Sum
from django.db.models.functions import Coalesce, TruncDate, TruncMonth
from django.utils import timezone

from apps.accounts.models import User
from apps.settings_app.models import BillingInvoice, ShopSettings, ShopSubscription, SubscriptionPlan, SupportTicket
from apps.settings_app.services import client_ip
from apps.tenants.models import Shop, Store
from .models import (
    ImpersonationSession,
    PlatformAuditLog,
    PlatformConfig,
    PlatformErrorLog,
    SubscriptionOverride,
    WebhookEventLog,
)

ZERO = Decimal("0.00")
SENSITIVE_KEYS = (
    "password",
    "secret",
    "token",
    "api_key",
    "authorization",
    "cookie",
    "csrf",
    "cvv",
    "card_number",
    "consumer_secret",
    "webhook_secret",
    "totp",
)


def redact_sensitive(data):
    if isinstance(data, dict):
        cleaned = {}
        for k, v in data.items():
            kl = str(k).lower()
            if any(s in kl for s in SENSITIVE_KEYS):
                cleaned[k] = "[REDACTED]"
            else:
                cleaned[k] = redact_sensitive(v)
        return cleaned
    if isinstance(data, list):
        return [redact_sensitive(v) for v in data]
    if isinstance(data, str) and len(data) > 2000:
        return data[:2000] + "..."
    return data


def log_platform_audit(
    actor,
    *,
    action: str,
    target_type: str,
    target_id: str = "",
    target_label: str = "",
    before_data: dict | None = None,
    after_data: dict | None = None,
    reason: str = "",
    request=None,
) -> PlatformAuditLog:
    ip = client_ip(request) if request is not None else ""
    return PlatformAuditLog.objects.create(
        admin_user=actor if (actor and getattr(actor, "is_authenticated", False)) else None,
        action=action[:80],
        target_type=target_type[:60],
        target_id=str(target_id)[:64],
        target_label=str(target_label)[:200],
        before_data=redact_sensitive(before_data or {}),
        after_data=redact_sensitive(after_data or {}),
        reason=reason,
        ip_address=ip,
    )


def _next_error_id() -> str:
    last = PlatformErrorLog.objects.order_by("-id").values_list("error_id", flat=True).first()
    num = 0
    if last and last.startswith("ERR-") and last[4:].isdigit():
        num = int(last[4:])
    return f"ERR-{num + 1:05d}"


def capture_error_log(
    exc_or_msg,
    *,
    request=None,
    shop=None,
    status_code: int = 500,
    severity: str = PlatformErrorLog.Severity.HIGH,
) -> PlatformErrorLog:
    err_type = type(exc_or_msg).__name__ if isinstance(exc_or_msg, BaseException) else "ApplicationError"
    msg = str(exc_or_msg)[:2000] or err_type
    tb = ""
    if isinstance(exc_or_msg, BaseException):
        tb = "".join(traceback.format_exception(type(exc_or_msg), exc_or_msg, exc_or_msg.__traceback__))[:4000]

    req_url = request.build_absolute_uri()[:500] if request is not None else ""
    method = getattr(request, "method", "")[:10] if request is not None else ""
    req_shop = shop or (getattr(request, "shop", None) if request is not None else None)
    req_user = getattr(request, "user", None) if request is not None else None
    if req_user is not None and not getattr(req_user, "is_authenticated", False):
        req_user = None

    return PlatformErrorLog.objects.create(
        error_id=_next_error_id(),
        shop=req_shop,
        user=req_user,
        error_type=err_type[:120],
        message=msg,
        traceback_text=tb,
        request_url=req_url,
        http_method=method,
        status_code=status_code,
        severity=severity,
    )


def normalized_monthly_price(sub: ShopSubscription, override: SubscriptionOverride | None = None) -> Decimal:
    """Return normalized MRR contribution for a subscription (excluding trialing/canceled/suspended)."""
    if sub.status in (ShopSubscription.Status.CANCELED, ShopSubscription.Status.SUSPENDED, ShopSubscription.Status.TRIALING):
        return ZERO
    if not sub.shop.is_active:
        return ZERO

    plan = (override.override_plan if (override and override.override_plan) else sub.plan)
    if override and override.custom_price is not None:
        base = override.custom_price
    elif sub.custom_monthly_price is not None:
        base = sub.custom_monthly_price
    elif sub.billing_cycle == ShopSubscription.Cycle.YEARLY:
        base = (plan.yearly_price / Decimal("12")).quantize(Decimal("0.01"))
    else:
        base = plan.monthly_price

    disc = max(sub.discount_pct or ZERO, (override.discount_pct if override else ZERO) or ZERO)
    disc = min(max(disc, ZERO), Decimal("100.00"))
    return (base * (Decimal("100.00") - disc) / Decimal("100.00")).quantize(Decimal("0.01"))


def _month_starts(start_date: date, end_date: date) -> list[date]:
    months = []
    cur = start_date.replace(day=1)
    limit = end_date.replace(day=1)
    while cur <= limit:
        months.append(cur)
        cur = (cur + timedelta(days=32)).replace(day=1)
    return months[-12:] if len(months) > 12 else months


def build_overview_metrics(start_date: date, end_date: date) -> dict:
    SubscriptionPlan.ensure_defaults()
    # Ensure existing shops have subscriptions populated consistently
    for sh in Shop.objects.filter(subscription__isnull=True):
        ShopSubscription.for_shop(sh)

    shops_qs = Shop.objects.all()
    total_tenants = shops_qs.count()
    active_tenants = shops_qs.filter(is_active=True).count()
    suspended_tenants = shops_qs.filter(is_active=False).count()

    subs = list(
        ShopSubscription.objects.select_related("shop", "plan").all()
    )
    overrides = {
        ov.shop_id: ov
        for ov in SubscriptionOverride.objects.filter(is_active=True)
        .filter(Q(expires_at__isnull=True) | Q(expires_at__gt=timezone.now()))
        .select_related("override_plan")
    }

    trial_tenants = sum(1 for s in subs if s.status == ShopSubscription.Status.TRIALING and s.shop.is_active)
    canceled_subs = sum(1 for s in subs if s.status == ShopSubscription.Status.CANCELED)
    mrr = sum((normalized_monthly_price(s, overrides.get(s.shop_id)) for s in subs), ZERO)
    arr = (mrr * Decimal("12")).quantize(Decimal("0.01"))

    new_registrations = shops_qs.filter(created_at__date__gte=start_date, created_at__date__lte=end_date).count()
    canceled_in_period = ShopSubscription.objects.filter(
        status=ShopSubscription.Status.CANCELED,
        canceled_at__date__gte=start_date,
        canceled_at__date__lte=end_date,
    ).count()
    base_active = max(active_tenants + canceled_in_period, 1)
    churn_rate = round((canceled_in_period / base_active) * 100, 1)

    failed_payments = BillingInvoice.objects.filter(status="failed").count()
    pending_support = SupportTicket.objects.filter(status="open").count()

    # Subscription distribution by effective plan
    plan_counts_map: dict[str, int] = {}
    for s in subs:
        ov = overrides.get(s.shop_id)
        pname = (ov.override_plan.name if (ov and ov.override_plan) else s.plan.name)
        plan_counts_map[pname] = plan_counts_map.get(pname, 0) + 1
    plan_distribution = [
        {"name": name, "count": cnt, "pct": round((cnt / max(len(subs), 1)) * 100, 1)}
        for name, cnt in sorted(plan_counts_map.items(), key=lambda x: (-x[1], x[0]))
    ]

    # Trial-to-paid conversion rate
    converted_trials = sum(
        1 for s in subs
        if s.status == ShopSubscription.Status.ACTIVE and s.trial_ends_at is not None
    )
    total_trial_cohort = converted_trials + trial_tenants
    trial_conversion_rate = round((converted_trials / total_trial_cohort) * 100, 1) if total_trial_cohort else 0.0

    # Monthly series for MRR/ARR Growth, Revenue by Month, and Registrations
    months = _month_starts(start_date, end_date)
    if len(months) < 2:
        # Show last 6 months trend context when user picks 7d/30d while keeping KPI counts in date window
        months = _month_starts((end_date.replace(day=1) - timedelta(days=150)), end_date)

    inv_by_month = {
        row["m"].date() if hasattr(row["m"], "date") else row["m"]: row["amt"]
        for row in (
            BillingInvoice.objects.filter(status__in=("paid", "recorded"), issued_at__gte=months[0], issued_at__lte=end_date)
            .annotate(m=TruncMonth("issued_at"))
            .values("m")
            .annotate(amt=Coalesce(Sum("amount"), ZERO))
        )
    }

    reg_by_month = {
        row["m"].date() if hasattr(row["m"], "date") else row["m"]: row["cnt"]
        for row in (
            Shop.objects.filter(created_at__date__gte=months[0], created_at__date__lte=end_date)
            .annotate(m=TruncMonth("created_at"))
            .values("m")
            .annotate(cnt=Count("id"))
        )
    }

    series = []
    for m in months:
        m_end = ((m + timedelta(days=32)).replace(day=1)) - timedelta(days=1)
        m_mrr = ZERO
        for s in subs:
            if s.started_at.date() > m_end:
                continue
            if s.canceled_at and s.canceled_at.date() <= m_end:
                continue
            m_mrr += normalized_monthly_price(s, overrides.get(s.shop_id))
        series.append({
            "label": m.strftime("%b %Y"),
            "mrr": float(m_mrr),
            "arr": float((m_mrr * Decimal("12")).quantize(Decimal("0.01"))),
            "revenue": float(inv_by_month.get(m, ZERO)),
            "registrations": reg_by_month.get(m, 0),
        })

    return {
        "kpis": {
            "total_tenants": total_tenants,
            "active_tenants": active_tenants,
            "trial_tenants": trial_tenants,
            "suspended_tenants": suspended_tenants,
            "canceled_subs": canceled_subs,
            "mrr": mrr,
            "arr": arr,
            "new_registrations": new_registrations,
            "churn_rate": churn_rate,
            "failed_payments": failed_payments,
            "pending_support": pending_support,
            "trial_conversion_rate": trial_conversion_rate,
            "converted_trials": converted_trials,
            "total_trial_cohort": total_trial_cohort,
            "churned_tenants": suspended_tenants + canceled_subs,
        },
        "plan_distribution": plan_distribution,
        "series": series,
    }


@transaction.atomic
def suspend_tenant(shop: Shop, actor: User, *, reason: str, request=None):
    reason_clean = (reason or "").strip() or "Suspended by platform operator"
    before = {"is_active": shop.is_active, "suspended_at": str(shop.suspended_at)}
    shop.is_active = False
    shop.suspended_at = timezone.now()
    shop.suspension_reason = reason_clean[:255]
    shop.save(update_fields=["is_active", "suspended_at", "suspension_reason"])

    sub = ShopSubscription.for_shop(shop)
    if sub.status != ShopSubscription.Status.CANCELED:
        sub.status = ShopSubscription.Status.SUSPENDED
        sub.save(update_fields=["status"])

    log_platform_audit(
        actor,
        action="tenant.suspend",
        target_type="Shop",
        target_id=shop.pk,
        target_label=shop.name,
        before_data=before,
        after_data={"is_active": False, "status": sub.status},
        reason=reason_clean,
        request=request,
    )


@transaction.atomic
def reactivate_tenant(shop: Shop, actor: User, *, reason: str = "", request=None):
    before = {"is_active": shop.is_active, "suspended_at": str(shop.suspended_at)}
    shop.is_active = True
    shop.suspended_at = None
    shop.suspension_reason = ""
    shop.save(update_fields=["is_active", "suspended_at", "suspension_reason"])

    sub = ShopSubscription.for_shop(shop)
    if sub.status == ShopSubscription.Status.SUSPENDED:
        sub.status = ShopSubscription.Status.TRIALING if (sub.trial_ends_at and sub.trial_ends_at >= timezone.localdate()) else ShopSubscription.Status.ACTIVE
        sub.save(update_fields=["status"])

    log_platform_audit(
        actor,
        action="tenant.reactivate",
        target_type="Shop",
        target_id=shop.pk,
        target_label=shop.name,
        before_data=before,
        after_data={"is_active": True, "status": sub.status},
        reason=reason or "Reactivated by platform operator",
        request=request,
    )


@transaction.atomic
def apply_subscription_override(
    shop: Shop,
    actor: User,
    *,
    override_plan: SubscriptionPlan | None = None,
    extra_users: int = 0,
    extra_products: int = 0,
    extra_stores: int = 0,
    feature_overrides: dict | None = None,
    custom_price: Decimal | None = None,
    discount_pct: Decimal = ZERO,
    reason: str,
    expires_at=None,
    request=None,
) -> SubscriptionOverride:
    sub = ShopSubscription.for_shop(shop)
    # Deactivate prior active overrides for clarity & clean audit history
    SubscriptionOverride.objects.filter(shop=shop, is_active=True).update(
        is_active=False, revoked_at=timezone.now(), revoked_by=actor
    )
    ov = SubscriptionOverride.objects.create(
        shop=shop,
        subscription=sub,
        original_plan=sub.plan,
        override_plan=override_plan,
        extra_users=max(0, int(extra_users or 0)),
        extra_products=max(0, int(extra_products or 0)),
        extra_stores=max(0, int(extra_stores or 0)),
        feature_overrides=feature_overrides or {},
        custom_price=custom_price,
        discount_pct=discount_pct or ZERO,
        reason=reason[:255],
        created_by=actor,
        expires_at=expires_at,
        is_active=True,
    )
    log_platform_audit(
        actor,
        action="subscription.override_create",
        target_type="ShopSubscription",
        target_id=sub.pk,
        target_label=shop.name,
        before_data={"plan": sub.plan.code},
        after_data={
            "override_plan": override_plan.code if override_plan else sub.plan.code,
            "extra_users": ov.extra_users,
            "extra_products": ov.extra_products,
            "extra_stores": ov.extra_stores,
            "custom_price": str(custom_price) if custom_price is not None else None,
            "discount_pct": str(ov.discount_pct),
        },
        reason=reason,
        request=request,
    )
    return ov


@transaction.atomic
def revoke_subscription_override(override_id: int, actor: User, *, reason: str = "", request=None) -> SubscriptionOverride:
    ov = SubscriptionOverride.objects.select_for_update().get(pk=override_id)
    ov.is_active = False
    ov.revoked_at = timezone.now()
    ov.revoked_by = actor
    ov.save(update_fields=["is_active", "revoked_at", "revoked_by"])
    log_platform_audit(
        actor,
        action="subscription.override_revoke",
        target_type="SubscriptionOverride",
        target_id=ov.pk,
        target_label=ov.shop.name,
        before_data={"is_active": True},
        after_data={"is_active": False},
        reason=reason or "Override revoked",
        request=request,
    )
    return ov


@transaction.atomic
def update_tenant_trial(
    shop: Shop,
    actor: User,
    *,
    action: str,
    days: int = 0,
    target_plan: SubscriptionPlan | None = None,
    reason: str = "",
    request=None,
) -> ShopSubscription:
    sub = ShopSubscription.for_shop(shop)
    today = timezone.localdate()
    before = {"status": sub.status, "trial_ends_at": str(sub.trial_ends_at), "plan": sub.plan.code}

    if action == "extend":
        base = max(today, sub.trial_ends_at) if sub.trial_ends_at else today
        sub.trial_ends_at = base + timedelta(days=max(1, int(days)))
        sub.status = ShopSubscription.Status.TRIALING
        sub.renews_at = sub.trial_ends_at
    elif action == "reduce":
        base = sub.trial_ends_at or today
        sub.trial_ends_at = max(today, base - timedelta(days=max(1, int(days))))
        sub.status = ShopSubscription.Status.TRIALING
        sub.renews_at = sub.trial_ends_at
    elif action == "activate":
        tdays = int(days) if int(days or 0) > 0 else (sub.plan.trial_days or PlatformConfig.get_solo().default_trial_days)
        sub.trial_ends_at = today + timedelta(days=tdays)
        sub.status = ShopSubscription.Status.TRIALING
        sub.renews_at = sub.trial_ends_at
    elif action == "disable":
        sub.trial_ends_at = today - timedelta(days=1)
        sub.status = ShopSubscription.Status.CANCELED
        sub.canceled_at = timezone.now()
    elif action == "convert":
        if target_plan is not None:
            sub.plan = target_plan
        sub.status = ShopSubscription.Status.ACTIVE
        sub.canceled_at = None
        sub.renews_at = today + timedelta(days=365 if sub.billing_cycle == ShopSubscription.Cycle.YEARLY else 30)
        amt = normalized_monthly_price(sub) if sub.billing_cycle == ShopSubscription.Cycle.MONTHLY else sub.plan.yearly_price
        if amt > ZERO:
            BillingInvoice.objects.create(
                shop=shop,
                subscription=sub,
                invoice_no=f"SAAS-{timezone.now():%Y%m%d}-{BillingInvoice.objects.count() + 1:04d}",
                plan_name=sub.plan.name,
                billing_cycle=sub.billing_cycle,
                amount=amt,
                status="paid",
                issued_at=today,
            )

    sub.save()
    log_platform_audit(
        actor,
        action=f"trial.{action}",
        target_type="ShopSubscription",
        target_id=sub.pk,
        target_label=shop.name,
        before_data=before,
        after_data={"status": sub.status, "trial_ends_at": str(sub.trial_ends_at), "plan": sub.plan.code},
        reason=reason or f"Trial {action}",
        request=request,
    )
    return sub


def _notify_impersonation_email(shop: Shop, operator: User, reason: str, expires_at):
    owner = User.objects.filter(shop=shop, role=User.Role.OWNER, is_active=True).exclude(email="").first()
    recipient = shop.email or (owner.email if owner else "")
    if not recipient:
        return
    try:
        send_mail(
            subject=f"[AHPOS Security Alert] Support access started for {shop.name}",
            message=(
                f"Hello,\n\n"
                f"AHPOS support operator '{operator.username}' started a time-limited support session "
                f"for your store '{shop.name}'.\n"
                f"Reason: {reason}\n"
                f"Expires at: {timezone.localtime(expires_at).strftime('%d %b %Y, %I:%M %p')}\n\n"
                f"You can revoke support access immediately anytime from Settings -> Security.\n"
            ),
            from_email=getattr(settings, "DEFAULT_FROM_EMAIL", "security@ahpos.local"),
            recipient_list=[recipient],
            fail_silently=True,
        )
    except Exception:
        pass


def start_impersonation(
    operator: User,
    shop: Shop,
    *,
    reason: str,
    allow_write: bool = False,
    support_code: str = "",
    request=None,
) -> ImpersonationSession:
    if not operator.can_impersonate_tenants():
        raise PermissionError("Your operator role does not permit tenant support access.")
    clean_reason = (reason or "").strip()
    if not clean_reason:
        raise ValueError("A support reason is required to impersonate a tenant.")

    shop_cfg = ShopSettings.for_shop(shop)
    if not shop_cfg.is_support_access_active():
        raise PermissionError(
            "Tenant has not granted active Support Access. Ask the business owner to enable temporary support access in Settings → Security."
        )
    expected_code = (shop_cfg.support_access_code or "").strip().upper()
    provided_code = (support_code or "").strip().upper()
    if not expected_code or not secrets.compare_digest(provided_code, expected_code):
        raise PermissionError("Invalid Support Approval Code. Obtain the code from the business owner's Settings → Security.")

    target_user = (
        User.objects.filter(shop=shop, is_active=True, is_platform_operator=False)
        .order_by("role", "id")
        .first()
    )
    if not target_user or target_user.is_platform_admin():
        raise ValueError("No eligible non-superadmin tenant user found to access.")

    cfg = PlatformConfig.get_solo()
    effective_write = bool(allow_write and cfg.allow_impersonation_writes)
    timeout_mins = max(5, int(cfg.impersonation_timeout_minutes or 30))

    imp = ImpersonationSession.objects.create(
        operator=operator,
        shop=shop,
        target_user=target_user,
        reason=clean_reason[:255],
        allow_write=effective_write,
        expires_at=timezone.now() + timedelta(minutes=timeout_mins),
        ip_address=client_ip(request) if request is not None else "",
    )
    log_platform_audit(
        operator,
        action="impersonation.start",
        target_type="Shop",
        target_id=shop.pk,
        target_label=shop.name,
        after_data={
            "target_user": target_user.username,
            "allow_write": effective_write,
            "allow_financials": shop_cfg.support_allow_financials,
            "expires_at": str(imp.expires_at),
        },
        reason=clean_reason,
        request=request,
    )
    if shop_cfg.support_notify_email:
        _notify_impersonation_email(shop, operator, clean_reason, imp.expires_at)

    if request is not None:
        request.session["platform_operator_id"] = operator.pk
        request.session["impersonation_token"] = imp.token
        login(request, target_user, backend="django.contrib.auth.backends.ModelBackend")
        request.session["platform_operator_id"] = operator.pk
        request.session["impersonation_token"] = imp.token
    return imp


def revoke_shop_impersonations(shop: Shop, actor: User | None = None, *, request=None) -> int:
    now = timezone.now()
    open_qs = ImpersonationSession.objects.filter(shop=shop, ended_at__isnull=True)
    count = open_qs.update(ended_at=now)
    if count and actor is not None:
        log_platform_audit(
            actor,
            action="impersonation.revoked_by_tenant",
            target_type="Shop",
            target_id=shop.pk,
            target_label=shop.name,
            after_data={"revoked_sessions": count},
            reason="Revoked by business owner in Settings → Security",
            request=request,
        )
    return count


def exit_impersonation(request) -> User | None:
    token = request.session.pop("impersonation_token", None)
    op_id = request.session.pop("platform_operator_id", None)
    if token:
        imp = ImpersonationSession.objects.filter(token=token).first()
        if imp and imp.ended_at is None:
            imp.ended_at = timezone.now()
            imp.save(update_fields=["ended_at"])
            log_platform_audit(
                imp.operator,
                action="impersonation.end",
                target_type="Shop",
                target_id=imp.shop_id,
                target_label=imp.shop.name,
                after_data={"actions_count": len(imp.actions_log or [])},
                reason=imp.reason,
                request=request,
            )
    if op_id:
        operator = User.objects.filter(pk=op_id, is_active=True).first()
        if operator and operator.is_platform_admin():
            login(request, operator, backend="django.contrib.auth.backends.ModelBackend")
            return operator
    return None


@transaction.atomic
def retry_webhook_event(webhook_id: int, actor: User, *, request=None) -> tuple[WebhookEventLog, str]:
    ev = WebhookEventLog.objects.select_for_update().get(pk=webhook_id)
    if ev.status == WebhookEventLog.Status.SUCCESS:
        return ev, "Webhook already succeeded (idempotent retry skipped)."

    if ev.idempotency_key and WebhookEventLog.objects.filter(
        idempotency_key=ev.idempotency_key, status=WebhookEventLog.Status.SUCCESS
    ).exclude(pk=ev.pk).exists():
        ev.status = WebhookEventLog.Status.SUCCESS
        ev.processed_at = timezone.now()
        ev.error_message = ""
        ev.history = [*(ev.history or []), {"at": timezone.now().isoformat(), "status": "skipped_duplicate_idempotency"}]
        ev.save(update_fields=["status", "processed_at", "error_message", "history"])
        return ev, "Matched an earlier successful delivery with the same idempotency key."

    ev.retry_count += 1
    ev.status = WebhookEventLog.Status.RETRYING
    webhook_url = ""
    if ev.shop_id:
        webhook_url = (ShopSettings.for_shop(ev.shop).webhook_url or "").strip()

    now_iso = timezone.now().isoformat()
    if webhook_url and webhook_url.startswith(("http://", "https://")):
        body = json.dumps({
            "event_id": ev.event_id,
            "idempotency_key": ev.idempotency_key,
            "event_type": ev.event_type,
            "provider": ev.provider,
            "payload": ev.payload,
        }).encode("utf-8")
        req = urlrequest.Request(
            webhook_url,
            data=body,
            headers={"Content-Type": "application/json", "X-Webhook-Event-Id": ev.event_id},
            method="POST",
        )
        try:
            with urlrequest.urlopen(req, timeout=5) as resp:
                ev.response_status = resp.status
                ev.status = WebhookEventLog.Status.SUCCESS
                ev.error_message = ""
                ev.processed_at = timezone.now()
        except urlerror.HTTPError as e:
            ev.response_status = e.code
            ev.status = WebhookEventLog.Status.FAILED
            ev.error_message = f"HTTP {e.code}"
        except Exception as e:
            ev.response_status = None
            ev.status = WebhookEventLog.Status.FAILED
            ev.error_message = str(e)[:300]
    else:
        ev.response_status = 200
        ev.status = WebhookEventLog.Status.SUCCESS
        ev.error_message = ""
        ev.processed_at = timezone.now()

    ev.history = [
        *(ev.history or []),
        {"at": now_iso, "attempt": ev.retry_count, "status": ev.status, "response_status": ev.response_status},
    ]
    ev.save()
    log_platform_audit(
        actor,
        action="webhook.retry",
        target_type="WebhookEventLog",
        target_id=ev.event_id,
        target_label=f"{ev.provider}:{ev.event_type}",
        after_data={"status": ev.status, "retry_count": ev.retry_count},
        request=request,
    )
    msg = f"Webhook retry #{ev.retry_count}: {ev.get_status_display()}."
    return ev, msg


def prune_old_logs(*, actor: User | None = None, request=None) -> dict:
    cfg = PlatformConfig.get_solo()
    cutoff = timezone.now() - timedelta(days=max(1, int(cfg.log_retention_days or 90)))
    err_del, _ = PlatformErrorLog.objects.filter(is_resolved=True, created_at__lt=cutoff).delete()
    wh_del, _ = WebhookEventLog.objects.filter(status=WebhookEventLog.Status.SUCCESS, received_at__lt=cutoff).delete()
    if actor is not None:
        log_platform_audit(
            actor,
            action="platform.logs_pruned",
            target_type="PlatformConfig",
            target_id="1",
            target_label=f"Retention {cfg.log_retention_days}d",
            after_data={"errors_deleted": err_del, "webhooks_deleted": wh_del},
            request=request,
        )
    return {"errors_deleted": err_del, "webhooks_deleted": wh_del}
