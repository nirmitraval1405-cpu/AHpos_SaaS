from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.contrib.auth import authenticate, login, logout
from django.core.paginator import Paginator
from django.db.models import Count, OuterRef, Q, Subquery, Sum
from django.db.models.functions import Coalesce, TruncMonth, TruncYear
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.text import slugify
from django.views.decorators.http import require_POST

from apps.accounts.models import User
from apps.catalog.models import Product
from apps.core.i18n import LANGUAGE_MAP, MAIN_LANGUAGES, SUPPORTED_LANGUAGES
from apps.sales.models import Sale
from apps.settings_app.entitlements import FEATURE_DESCRIPTIONS, effective_plan_and_limits
from apps.settings_app.models import BillingInvoice, ShopSettings, ShopSubscription, SubscriptionPlan, SupportTicket
from apps.tenants.models import Shop, Store
from .models import PlatformAuditLog, PlatformConfig, PlatformErrorLog, SubscriptionOverride, WebhookEventLog
from .permissions import platform_admin_required, rate_limit_sensitive
from .services import (
    apply_subscription_override,
    build_overview_metrics,
    log_platform_audit,
    normalized_monthly_price,
    reactivate_tenant,
    revoke_subscription_override,
    suspend_tenant,
    update_tenant_trial,
)

ZERO = Decimal("0.00")


def _parse_date_range(request) -> tuple[date, date, str]:
    today = timezone.localdate()
    preset = request.GET.get("range", "30d")
    raw_from = (request.GET.get("from") or "").strip()
    raw_to = (request.GET.get("to") or "").strip()

    if preset == "7d":
        return today - timedelta(days=6), today, "7d"
    if preset == "90d":
        return today - timedelta(days=89), today, "90d"
    if preset == "12m":
        return today - timedelta(days=364), today, "12m"
    if preset == "custom" and (raw_from or raw_to):
        try:
            s = date.fromisoformat(raw_from) if raw_from else today - timedelta(days=29)
            e = date.fromisoformat(raw_to) if raw_to else today
            return (min(s, e), max(s, e), "custom")
        except ValueError:
            pass
    return today - timedelta(days=29), today, "30d"


def _nav_ctx(request, section: str) -> dict:
    return {
        "platform_section": section,
        "platform_config": PlatformConfig.get_solo(),
        "open_errors_count": PlatformErrorLog.objects.filter(is_resolved=False).count(),
        "failed_webhooks_count": WebhookEventLog.objects.filter(status=WebhookEventLog.Status.FAILED).count(),
        "open_tickets_count": SupportTicket.objects.filter(status="open").count(),
    }


def platform_login(request):
    if request.user.is_authenticated and request.user.is_platform_admin():
        return redirect("platform:overview")

    error = ""
    if request.method == "POST":
        username = (request.POST.get("username") or "").strip()
        password = request.POST.get("password") or ""
        user = authenticate(request, username=username, password=password)
        if user is None:
            error = "Invalid username or password."
        elif not user.is_platform_admin():
            error = "Access denied: tenant accounts cannot sign in to the Platform Operator Console."
        else:
            login(request, user)
            log_platform_audit(
                user,
                action="operator.login",
                target_type="User",
                target_id=user.pk,
                target_label=user.username,
                request=request,
            )
            return redirect("platform:overview")

    return render(
        request,
        "platform_admin/login.html",
        {"error": error, "platform_config": PlatformConfig.get_solo()},
    )


@require_POST
def platform_logout(request):
    if request.user.is_authenticated and request.user.is_platform_admin():
        log_platform_audit(
            request.user,
            action="operator.logout",
            target_type="User",
            target_id=request.user.pk,
            target_label=request.user.username,
            request=request,
        )
    logout(request)
    return redirect("platform:login")


@platform_admin_required
def overview(request):
    start_date, end_date, range_key = _parse_date_range(request)
    metrics = build_overview_metrics(start_date, end_date)
    recent_tenants = Shop.objects.select_related("subscription__plan").order_by("-created_at")[:6]
    recent_audit = PlatformAuditLog.objects.select_related("admin_user")[:6]
    return render(
        request,
        "platform_admin/overview.html",
        {
            **_nav_ctx(request, "overview"),
            "range_key": range_key,
            "start_date": start_date.isoformat(),
            "end_date": end_date.isoformat(),
            "metrics": metrics,
            "recent_tenants": recent_tenants,
            "recent_audit": recent_audit,
        },
    )


@platform_admin_required
def platform_search(request):
    q = (request.GET.get("q") or "").strip()
    if not q:
        return JsonResponse({"results": []})

    results = []
    for sh in Shop.objects.filter(Q(name__icontains=q) | Q(email__icontains=q) | Q(phone__icontains=q)).order_by("name")[:6]:
        results.append({
            "kind": "Tenant",
            "title": sh.name,
            "subtitle": f"ID #{sh.pk} · {'Active' if sh.is_active else 'Suspended'}",
            "url": f"/platform/tenants/{sh.pk}/",
        })
    for err in PlatformErrorLog.objects.filter(Q(error_id__icontains=q) | Q(error_type__icontains=q) | Q(message__icontains=q))[:4]:
        results.append({
            "kind": "Error",
            "title": f"{err.error_id} · {err.error_type}",
            "subtitle": err.message[:70],
            "url": f"/platform/errors/{err.pk}/",
        })
    for wh in WebhookEventLog.objects.filter(Q(event_id__icontains=q) | Q(event_type__icontains=q) | Q(provider__icontains=q))[:4]:
        results.append({
            "kind": "Webhook",
            "title": f"{wh.provider}: {wh.event_type}",
            "subtitle": f"{wh.event_id} · {wh.status}",
            "url": f"/platform/webhooks/{wh.pk}/",
        })
    return JsonResponse({"results": results})


@platform_admin_required
def tenant_list(request):
    SubscriptionPlan.ensure_defaults()
    for sh in Shop.objects.filter(subscription__isnull=True):
        ShopSubscription.for_shop(sh)

    q = (request.GET.get("q") or "").strip()
    status_filter = (request.GET.get("status") or "").strip()
    plan_filter = (request.GET.get("plan") or "").strip()

    owner_name_sq = Subquery(
        User.objects.filter(shop=OuterRef("pk"), role=User.Role.OWNER).order_by("id").values("username")[:1]
    )
    qs = (
        Shop.objects.select_related("subscription__plan")
        .annotate(
            owner_username=owner_name_sq,
            users_count=Count("users", distinct=True),
            stores_count=Count("stores", distinct=True),
        )
        .order_by("-created_at", "-id")
    )
    if q:
        q_filter = Q(name__icontains=q) | Q(email__icontains=q) | Q(phone__icontains=q) | Q(owner_username__icontains=q)
        if q.isdigit():
            q_filter |= Q(pk=int(q))
        qs = qs.filter(q_filter)
    if status_filter == "active":
        qs = qs.filter(is_active=True, subscription__status=ShopSubscription.Status.ACTIVE)
    elif status_filter == "trialing":
        qs = qs.filter(subscription__status=ShopSubscription.Status.TRIALING)
    elif status_filter == "suspended":
        qs = qs.filter(Q(is_active=False) | Q(subscription__status=ShopSubscription.Status.SUSPENDED))
    elif status_filter == "canceled":
        qs = qs.filter(subscription__status=ShopSubscription.Status.CANCELED)
    if plan_filter:
        qs = qs.filter(subscription__plan__code=plan_filter)

    page_obj = Paginator(qs, 20).get_page(request.GET.get("page"))
    plans = SubscriptionPlan.objects.filter(is_active=True).order_by("sort_order")
    return render(
        request,
        "platform_admin/tenants.html",
        {
            **_nav_ctx(request, "tenants"),
            "page_obj": page_obj,
            "q": q,
            "status_filter": status_filter,
            "plan_filter": plan_filter,
            "plans": plans,
        },
    )


@platform_admin_required
def tenant_detail(request, pk):
    shop = get_object_or_404(Shop, pk=pk)
    sub = ShopSubscription.for_shop(shop)
    eff = effective_plan_and_limits(shop)
    users = User.objects.filter(shop=shop).select_related("store").order_by("role", "id")
    stores = Store.objects.filter(shop=shop).order_by("-is_main", "id")
    invoices = BillingInvoice.objects.filter(shop=shop).order_by("-id")[:25]
    overrides = SubscriptionOverride.objects.filter(shop=shop).select_related("original_plan", "override_plan", "created_by")[:15]
    errors = PlatformErrorLog.objects.filter(shop=shop)[:10]
    webhooks = WebhookEventLog.objects.filter(shop=shop)[:10]
    audit_logs = PlatformAuditLog.objects.filter(
        Q(target_type="Shop", target_id=str(shop.pk)) | Q(target_type="ShopSubscription", target_id=str(sub.pk))
    ).select_related("admin_user")[:20]

    owner_user = users.filter(role=User.Role.OWNER).first() or users.first()
    stats = {
        "products_count": Product.objects.filter(shop=shop).count(),
        "sales_count": Sale.objects.filter(shop=shop, is_void=False).count(),
        "sales_total": Sale.objects.filter(shop=shop, is_void=False).aggregate(t=Coalesce(Sum("total"), ZERO))["t"],
        "stores_count": stores.filter(is_active=True).count(),
        "users_count": users.filter(is_active=True).count(),
    }
    tenant_cfg = ShopSettings.for_shop(shop)
    return render(
        request,
        "platform_admin/tenant_detail.html",
        {
            **_nav_ctx(request, "tenants"),
            "tenant": shop,
            "tenant_settings": tenant_cfg,
            "supported_languages": SUPPORTED_LANGUAGES,
            "main_languages": MAIN_LANGUAGES,
            "tenant_allowed_langs": set(tenant_cfg.get_allowed_language_codes()),
            "tenant_all_langs": tenant_cfg.is_all_languages_enabled(),
            "owner_user": owner_user,
            "sub": sub,
            "eff": eff,
            "plans": SubscriptionPlan.objects.filter(is_active=True).order_by("sort_order"),
            "feature_choices": FEATURE_DESCRIPTIONS,
            "users": users,
            "stores": stores,
            "invoices": invoices,
            "overrides": overrides,
            "errors": errors,
            "webhooks": webhooks,
            "audit_logs": audit_logs,
            "stats": stats,
            "platform_cfg": PlatformConfig.get_solo(),
        },
    )


@platform_admin_required
@require_POST
def tenant_edit(request, pk):
    shop = get_object_or_404(Shop, pk=pk)
    before = {"name": shop.name, "email": shop.email, "phone": shop.phone, "gst_no": shop.gst_no}
    name = (request.POST.get("name") or "").strip()
    if not name:
        messages.error(request, "Business name cannot be empty.")
        return redirect("platform:tenant_detail", pk=pk)

    shop.name = name[:150]
    shop.email = (request.POST.get("email") or "").strip()[:254]
    shop.phone = (request.POST.get("phone") or "").strip()[:20]
    shop.gst_no = (request.POST.get("gst_no") or "").strip().upper()[:15]
    shop.address = (request.POST.get("address") or "").strip()
    shop.save(update_fields=["name", "email", "phone", "gst_no", "address"])

    log_platform_audit(
        request.user,
        action="tenant.edit",
        target_type="Shop",
        target_id=shop.pk,
        target_label=shop.name,
        before_data=before,
        after_data={"name": shop.name, "email": shop.email, "phone": shop.phone, "gst_no": shop.gst_no},
        reason=request.POST.get("reason") or "Tenant profile updated",
        request=request,
    )
    messages.success(request, "Tenant details updated.")
    return redirect("platform:tenant_detail", pk=pk)


@platform_admin_required
@require_POST
@rate_limit_sensitive("tenant_suspend", limit=20, window=60)
def tenant_suspend(request, pk):
    shop = get_object_or_404(Shop, pk=pk)
    reason = (request.POST.get("reason") or "").strip()
    if not reason:
        messages.error(request, "Please provide a reason for suspending the tenant.")
        return redirect("platform:tenant_detail", pk=pk)
    suspend_tenant(shop, request.user, reason=reason, request=request)
    messages.success(request, f"{shop.name} has been suspended.")
    return redirect("platform:tenant_detail", pk=pk)


@platform_admin_required
@require_POST
@rate_limit_sensitive("tenant_reactivate", limit=20, window=60)
def tenant_reactivate(request, pk):
    shop = get_object_or_404(Shop, pk=pk)
    reactivate_tenant(shop, request.user, reason=request.POST.get("reason") or "", request=request)
    messages.success(request, f"{shop.name} has been reactivated.")
    return redirect("platform:tenant_detail", pk=pk)


@platform_admin_required
@require_POST
@rate_limit_sensitive("tenant_delete", limit=10, window=60)
def tenant_delete(request, pk):
    shop = get_object_or_404(Shop, pk=pk)
    confirm_name = (request.POST.get("confirm_name") or "").strip()
    if confirm_name != shop.name:
        messages.error(request, f"Deletion blocked: type exact business name '{shop.name}' to confirm.")
        return redirect("platform:tenant_detail", pk=pk)

    label = shop.name
    sid = str(shop.pk)
    shop.delete()
    log_platform_audit(
        request.user,
        action="tenant.delete",
        target_type="Shop",
        target_id=sid,
        target_label=label,
        reason=request.POST.get("reason") or "Permanent deletion",
        request=request,
    )
    messages.success(request, f"Tenant '{label}' permanently deleted.")
    return redirect("platform:tenants")


@platform_admin_required
def subscription_list(request):
    SubscriptionPlan.ensure_defaults()
    for sh in Shop.objects.filter(subscription__isnull=True):
        ShopSubscription.for_shop(sh)

    status_filter = (request.GET.get("status") or "").strip()
    qs = ShopSubscription.objects.select_related("shop", "plan").order_by("-updated_at", "-id")
    if status_filter:
        qs = qs.filter(status=status_filter)

    page_obj = Paginator(qs, 25).get_page(request.GET.get("page"))
    overrides = SubscriptionOverride.objects.filter(is_active=True).select_related("shop", "override_plan", "original_plan")
    expiring_trials = ShopSubscription.objects.filter(
        status=ShopSubscription.Status.TRIALING,
        trial_ends_at__lte=timezone.localdate() + timedelta(days=7),
    ).select_related("shop", "plan").order_by("trial_ends_at")
    return render(
        request,
        "platform_admin/subscriptions.html",
        {
            **_nav_ctx(request, "subscriptions"),
            "page_obj": page_obj,
            "status_filter": status_filter,
            "active_overrides": overrides,
            "expiring_trials": expiring_trials,
            "plans": SubscriptionPlan.objects.filter(is_active=True).order_by("sort_order"),
        },
    )


@platform_admin_required
@require_POST
def tenant_override_save(request, pk):
    shop = get_object_or_404(Shop, pk=pk)
    reason = (request.POST.get("reason") or "").strip()
    if not reason:
        messages.error(request, "A reason is required for every subscription override.")
        return redirect("platform:tenant_detail", pk=pk)

    plan_id = request.POST.get("override_plan") or ""
    ov_plan = get_object_or_404(SubscriptionPlan, pk=plan_id) if plan_id else None

    try:
        custom_price_raw = (request.POST.get("custom_price") or "").strip()
        custom_price = Decimal(custom_price_raw).quantize(Decimal("0.01")) if custom_price_raw else None
        disc = Decimal((request.POST.get("discount_pct") or "0").strip()).quantize(Decimal("0.01"))
        extra_users = int(request.POST.get("extra_users") or 0)
        extra_products = int(request.POST.get("extra_products") or 0)
        extra_stores = int(request.POST.get("extra_stores") or 0)
    except (InvalidOperation, ValueError):
        messages.error(request, "Enter valid numbers for custom price, discount, or extra limits.")
        return redirect("platform:tenant_detail", pk=pk)

    exp_raw = (request.POST.get("expires_at") or "").strip()
    expires_at = None
    if exp_raw:
        try:
            d = date.fromisoformat(exp_raw)
            expires_at = timezone.make_aware(datetime.combine(d, datetime.max.time().replace(microsecond=0)))
        except ValueError:
            messages.error(request, "Invalid expiry date format.")
            return redirect("platform:tenant_detail", pk=pk)

    feature_overrides = {}
    for key in FEATURE_DESCRIPTIONS:
        val = request.POST.get(f"feat_{key}")
        if val == "on":
            feature_overrides[key] = True
        elif val == "off":
            feature_overrides[key] = False

    apply_subscription_override(
        shop,
        request.user,
        override_plan=ov_plan,
        extra_users=extra_users,
        extra_products=extra_products,
        extra_stores=extra_stores,
        feature_overrides=feature_overrides,
        custom_price=custom_price,
        discount_pct=disc,
        reason=reason,
        expires_at=expires_at,
        request=request,
    )
    messages.success(request, "Subscription override applied and logged.")
    return redirect("platform:tenant_detail", pk=pk)


@platform_admin_required
@require_POST
def tenant_language_access(request, pk):
    shop = get_object_or_404(Shop, pk=pk)
    cfg = ShopSettings.for_shop(shop)
    before = {
        "allowed_languages": ["*"] if cfg.is_all_languages_enabled() else cfg.get_allowed_language_codes(),
        "language": cfg.language,
    }
    all_mode = request.POST.get("allow_all_languages") == "1"
    active_choice = (request.POST.get("active_language") or "").strip()

    if all_mode:
        ordered = ["*"]
        if active_choice in LANGUAGE_MAP:
            cfg.language = active_choice
        summary = "All World Languages (100+)"
    else:
        selected = [c for c in request.POST.getlist("allowed_languages") if c in LANGUAGE_MAP]
        if "en" not in selected:
            selected.insert(0, "en")
        ordered = [code for code, _lbl in SUPPORTED_LANGUAGES if code in set(selected)]
        if active_choice in LANGUAGE_MAP:
            if active_choice not in set(ordered):
                ordered = [code for code, _lbl in SUPPORTED_LANGUAGES if code in (set(ordered) | {active_choice})]
            cfg.language = active_choice
        elif cfg.language not in set(ordered):
            cfg.language = "en"
        summary = ", ".join(ordered)

    cfg.allowed_languages = ordered
    cfg.save(update_fields=["allowed_languages", "language"])

    log_platform_audit(
        request.user,
        action="tenant.language_access.updated",
        target_type="Shop",
        target_id=shop.pk,
        target_label=shop.name,
        reason=f"Granted languages: {summary}",
        before_data=before,
        after_data={"allowed_languages": ordered, "language": cfg.language},
        request=request,
    )
    messages.success(request, f"Updated allowed languages for {shop.name} ({summary}).")
    return redirect("platform:tenant_detail", pk=pk)


@platform_admin_required
@require_POST
def override_revoke(request, pk):
    ov = get_object_or_404(SubscriptionOverride, pk=pk)
    revoke_subscription_override(ov.pk, request.user, reason=request.POST.get("reason") or "", request=request)
    messages.success(request, f"Override revoked for {ov.shop.name}.")
    return redirect("platform:tenant_detail", pk=ov.shop_id)


@platform_admin_required
@require_POST
def tenant_trial_action(request, pk):
    shop = get_object_or_404(Shop, pk=pk)
    action = request.POST.get("action") or ""
    if action not in ("extend", "reduce", "activate", "disable", "convert"):
        messages.error(request, "Unknown trial action.")
        return redirect("platform:tenant_detail", pk=pk)
    try:
        days = int(request.POST.get("days") or 7)
    except ValueError:
        days = 7
    plan_id = request.POST.get("plan_id") or ""
    target_plan = get_object_or_404(SubscriptionPlan, pk=plan_id) if plan_id else None
    update_tenant_trial(
        shop,
        request.user,
        action=action,
        days=days,
        target_plan=target_plan,
        reason=request.POST.get("reason") or "",
        request=request,
    )
    messages.success(request, f"Trial updated ({action}) for {shop.name}.")
    return redirect("platform:tenant_detail", pk=pk)


@platform_admin_required
def plan_list(request):
    SubscriptionPlan.get_active_catalog()
    plans = SubscriptionPlan.objects.annotate(tenant_count=Count("shopsubscription")).order_by("sort_order", "monthly_price")
    return render(
        request,
        "platform_admin/plans.html",
        {
            **_nav_ctx(request, "plans"),
            "plans": plans,
            "feature_choices": FEATURE_DESCRIPTIONS,
        },
    )


@platform_admin_required
@require_POST
def plan_save(request):
    pid = request.POST.get("id") or ""
    plan = get_object_or_404(SubscriptionPlan, pk=pid) if pid else SubscriptionPlan()
    name = (request.POST.get("name") or "").strip()
    if not name:
        messages.error(request, "Plan name is required.")
        return redirect("platform:plans")
    code = slugify(request.POST.get("code") or name)
    if SubscriptionPlan.objects.filter(code=code).exclude(pk=plan.pk).exists():
        messages.error(request, f"Plan code '{code}' already exists.")
        return redirect("platform:plans")

    try:
        monthly = Decimal(request.POST.get("monthly_price") or "0").quantize(Decimal("0.01"))
        yearly = Decimal(request.POST.get("yearly_price") or "0").quantize(Decimal("0.01"))
        trial_days = max(0, int(request.POST.get("trial_days") or 14))
        max_users = max(1, int(request.POST.get("max_users") or 3))
        max_products = max(1, int(request.POST.get("max_products") or 200))
        max_stores = max(1, int(request.POST.get("max_stores") or 1))
        sort_order = max(0, int(request.POST.get("sort_order") or 10))
    except (InvalidOperation, ValueError):
        messages.error(request, "Invalid pricing or limit values.")
        return redirect("platform:plans")

    entitlements = {k: bool(request.POST.get(f"feat_{k}")) for k in FEATURE_DESCRIPTIONS}
    features = [line.strip() for line in (request.POST.get("features_text") or "").splitlines() if line.strip()]

    plan.code = code
    plan.name = name[:60]
    plan.monthly_price = monthly
    plan.yearly_price = yearly
    plan.trial_days = trial_days
    plan.max_users = max_users
    plan.max_products = max_products
    plan.max_stores = max_stores
    plan.sort_order = sort_order
    plan.entitlements = entitlements
    if features or not plan.pk:
        plan.features = features
    plan.is_active = bool(request.POST.get("is_active", "on"))
    plan.save()

    log_platform_audit(
        request.user,
        action="plan.save",
        target_type="SubscriptionPlan",
        target_id=plan.pk,
        target_label=plan.name,
        after_data={"code": plan.code, "monthly": str(monthly), "yearly": str(yearly), "max_stores": max_stores},
        request=request,
    )
    messages.success(request, f"Plan '{plan.name}' saved.")
    return redirect("platform:plans")


@platform_admin_required
@require_POST
def plan_toggle(request, pk):
    plan = get_object_or_404(SubscriptionPlan, pk=pk)
    plan.is_active = not plan.is_active
    plan.save(update_fields=["is_active"])
    log_platform_audit(
        request.user,
        action="plan.toggle",
        target_type="SubscriptionPlan",
        target_id=plan.pk,
        target_label=plan.name,
        after_data={"is_active": plan.is_active},
        request=request,
    )
    messages.success(request, f"Plan '{plan.name}' is now {'active' if plan.is_active else 'inactive'}.")
    return redirect("platform:plans")


@platform_admin_required
def revenue_dashboard(request):
    SubscriptionPlan.ensure_defaults()
    subs = list(ShopSubscription.objects.select_related("shop", "plan").all())
    overrides = {
        ov.shop_id: ov
        for ov in SubscriptionOverride.objects.filter(is_active=True)
        .filter(Q(expires_at__isnull=True) | Q(expires_at__gt=timezone.now()))
        .select_related("override_plan")
    }
    mrr = sum((normalized_monthly_price(s, overrides.get(s.shop_id)) for s in subs), ZERO)
    arr = (mrr * Decimal("12")).quantize(Decimal("0.01"))

    inv_qs = BillingInvoice.objects.select_related("shop", "subscription").order_by("-issued_at", "-id")
    paid_agg = inv_qs.filter(status__in=("paid", "recorded")).aggregate(
        total=Coalesce(Sum("amount"), ZERO),
        discounts=Coalesce(Sum("discount_amount"), ZERO),
    )
    pending_total = inv_qs.filter(status="pending").aggregate(t=Coalesce(Sum("amount"), ZERO))["t"]
    failed_count = inv_qs.filter(status="failed").count()
    refunds_total = inv_qs.aggregate(t=Coalesce(Sum("refunded_amount"), ZERO))["t"]

    monthly_breakdown = list(
        inv_qs.filter(status__in=("paid", "recorded"))
        .annotate(month=TruncMonth("issued_at"))
        .values("month")
        .annotate(collected=Coalesce(Sum("amount"), ZERO), discounts=Coalesce(Sum("discount_amount"), ZERO), count=Count("id"))
        .order_by("-month")[:12]
    )
    yearly_breakdown = list(
        inv_qs.filter(status__in=("paid", "recorded"))
        .annotate(year=TruncYear("issued_at"))
        .values("year")
        .annotate(collected=Coalesce(Sum("amount"), ZERO), discounts=Coalesce(Sum("discount_amount"), ZERO), count=Count("id"))
        .order_by("-year")[:5]
    )

    page_obj = Paginator(inv_qs, 25).get_page(request.GET.get("page"))
    return render(
        request,
        "platform_admin/revenue.html",
        {
            **_nav_ctx(request, "revenue"),
            "mrr": mrr,
            "arr": arr,
            "total_revenue": paid_agg["total"],
            "total_discounts": paid_agg["discounts"],
            "pending_total": pending_total,
            "failed_count": failed_count,
            "refunds_total": refunds_total,
            "paid_count": inv_qs.filter(status__in=("paid", "recorded")).count(),
            "pending_count": inv_qs.filter(status="pending").count(),
            "monthly_breakdown": monthly_breakdown,
            "yearly_breakdown": yearly_breakdown,
            "page_obj": page_obj,
        },
    )


@platform_admin_required
@require_POST
def invoice_status_update(request, pk):
    inv = get_object_or_404(BillingInvoice, pk=pk)
    new_status = (request.POST.get("status") or "").strip()
    if new_status not in ("paid", "pending", "failed", "refunded", "recorded"):
        messages.error(request, "Invalid invoice status.")
        return redirect("platform:revenue")
    before = {"status": inv.status, "refunded_amount": str(inv.refunded_amount)}
    inv.status = new_status
    if new_status == "refunded":
        inv.refunded_amount = inv.amount
    inv.save(update_fields=["status", "refunded_amount"])
    log_platform_audit(
        request.user,
        action="billing.invoice_update",
        target_type="BillingInvoice",
        target_id=inv.pk,
        target_label=inv.invoice_no,
        before_data=before,
        after_data={"status": inv.status, "refunded_amount": str(inv.refunded_amount)},
        reason=request.POST.get("reason") or "Manual invoice update",
        request=request,
    )
    messages.success(request, f"Invoice {inv.invoice_no} updated to {new_status}.")
    return redirect("platform:revenue")
