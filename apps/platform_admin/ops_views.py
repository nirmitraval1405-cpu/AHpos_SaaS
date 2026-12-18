from django.contrib import messages
from django.core.paginator import Paginator
from django.db.models import Count, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from apps.accounts.models import User
from apps.settings_app.models import SupportTicket
from apps.tenants.models import Shop
from .models import ImpersonationSession, PlatformAuditLog, PlatformConfig, PlatformErrorLog, WebhookEventLog
from .permissions import platform_admin_required, rate_limit_sensitive
from .services import exit_impersonation, log_platform_audit, prune_old_logs, retry_webhook_event, start_impersonation
from .views import _nav_ctx


@platform_admin_required
def support_access(request):
    tickets = SupportTicket.objects.select_related("shop", "user").order_by("status", "-id")[:50]
    impersonations = ImpersonationSession.objects.select_related("operator", "shop", "target_user")[:40]
    shops = Shop.objects.filter(is_active=True).order_by("name")
    return render(
        request,
        "platform_admin/support.html",
        {
            **_nav_ctx(request, "support"),
            "tickets": tickets,
            "impersonations": impersonations,
            "shops": shops,
            "platform_cfg": PlatformConfig.get_solo(),
        },
    )


@platform_admin_required
@require_POST
@rate_limit_sensitive("impersonate", limit=10, window=60)
def impersonate_tenant(request, pk):
    shop = get_object_or_404(Shop, pk=pk)
    reason = (request.POST.get("reason") or "").strip()
    allow_write = bool(request.POST.get("allow_write"))
    try:
        start_impersonation(request.user, shop, reason=reason, allow_write=allow_write, request=request)
    except (ValueError, PermissionError) as e:
        messages.error(request, str(e))
        return redirect("platform:tenant_detail", pk=pk)
    return redirect("dashboard")


@require_POST
def exit_impersonation_view(request):
    operator = exit_impersonation(request)
    if operator:
        messages.success(request, "Exited tenant impersonation session safely.")
        return redirect("platform:support")
    return redirect("accounts:login")


@platform_admin_required
@require_POST
def support_ticket_resolve(request, pk):
    ticket = get_object_or_404(SupportTicket, pk=pk)
    new_status = "closed" if ticket.status == "open" else "open"
    ticket.status = new_status
    ticket.save(update_fields=["status"])
    log_platform_audit(
        request.user,
        action="support.ticket_status",
        target_type="SupportTicket",
        target_id=ticket.pk,
        target_label=ticket.subject,
        after_data={"status": new_status},
        request=request,
    )
    messages.success(request, f"Ticket #{ticket.pk} marked {new_status}.")
    return redirect("platform:support")


@platform_admin_required
def error_list(request):
    q = (request.GET.get("q") or "").strip()
    sev = (request.GET.get("severity") or "").strip()
    res_status = (request.GET.get("resolved") or "").strip()
    tenant_id = (request.GET.get("tenant") or "").strip()

    qs = PlatformErrorLog.objects.select_related("shop", "resolved_by").order_by("-created_at", "-id")
    if q:
        qs = qs.filter(Q(error_id__icontains=q) | Q(error_type__icontains=q) | Q(message__icontains=q) | Q(request_url__icontains=q))
    if sev in dict(PlatformErrorLog.Severity.choices):
        qs = qs.filter(severity=sev)
    if res_status == "resolved":
        qs = qs.filter(is_resolved=True)
    elif res_status == "unresolved":
        qs = qs.filter(is_resolved=False)
    if tenant_id.isdigit():
        qs = qs.filter(shop_id=int(tenant_id))

    page_obj = Paginator(qs, 25).get_page(request.GET.get("page"))
    return render(
        request,
        "platform_admin/errors.html",
        {
            **_nav_ctx(request, "errors"),
            "page_obj": page_obj,
            "q": q,
            "severity": sev,
            "resolved": res_status,
            "tenant_id": tenant_id,
            "shops": Shop.objects.order_by("name"),
        },
    )


@platform_admin_required
def error_detail(request, pk):
    err = get_object_or_404(PlatformErrorLog.objects.select_related("shop", "user", "resolved_by"), pk=pk)
    related = PlatformErrorLog.objects.filter(error_type=err.error_type).exclude(pk=err.pk)[:8]
    return render(
        request,
        "platform_admin/error_detail.html",
        {
            **_nav_ctx(request, "errors"),
            "err": err,
            "related": related,
        },
    )


@platform_admin_required
@require_POST
def error_resolve(request, pk):
    err = get_object_or_404(PlatformErrorLog, pk=pk)
    notes = (request.POST.get("internal_notes") or "").strip()
    mark_resolved = request.POST.get("action", "resolve") == "resolve"
    err.internal_notes = notes or err.internal_notes
    err.is_resolved = mark_resolved
    err.resolved_by = request.user if mark_resolved else None
    err.resolved_at = timezone.now() if mark_resolved else None
    err.save(update_fields=["internal_notes", "is_resolved", "resolved_by", "resolved_at"])
    log_platform_audit(
        request.user,
        action="error.resolve" if mark_resolved else "error.reopen",
        target_type="PlatformErrorLog",
        target_id=err.error_id,
        target_label=err.error_type,
        reason=notes,
        request=request,
    )
    messages.success(request, f"{err.error_id} updated.")
    return redirect("platform:error_detail", pk=pk)


@platform_admin_required
def webhook_list(request):
    provider = (request.GET.get("provider") or "").strip()
    status = (request.GET.get("status") or "").strip()
    tenant_id = (request.GET.get("tenant") or "").strip()

    qs = WebhookEventLog.objects.select_related("shop").order_by("-received_at", "-id")
    if provider:
        qs = qs.filter(provider=provider)
    if status in dict(WebhookEventLog.Status.choices):
        qs = qs.filter(status=status)
    if tenant_id.isdigit():
        qs = qs.filter(shop_id=int(tenant_id))

    all_wh = WebhookEventLog.objects.all()
    stats = {
        "total": all_wh.count(),
        "success": all_wh.filter(status=WebhookEventLog.Status.SUCCESS).count(),
        "failed": all_wh.filter(status=WebhookEventLog.Status.FAILED).count(),
        "pending": all_wh.filter(status__in=(WebhookEventLog.Status.PENDING, WebhookEventLog.Status.RETRYING)).count(),
    }
    providers = list(WebhookEventLog.objects.values_list("provider", flat=True).distinct())
    page_obj = Paginator(qs, 25).get_page(request.GET.get("page"))
    return render(
        request,
        "platform_admin/webhooks.html",
        {
            **_nav_ctx(request, "webhooks"),
            "page_obj": page_obj,
            "stats": stats,
            "providers": providers,
            "provider": provider,
            "status": status,
            "tenant_id": tenant_id,
            "shops": Shop.objects.order_by("name"),
        },
    )


@platform_admin_required
def webhook_detail(request, pk):
    ev = get_object_or_404(WebhookEventLog.objects.select_related("shop"), pk=pk)
    return render(
        request,
        "platform_admin/webhook_detail.html",
        {**_nav_ctx(request, "webhooks"), "ev": ev},
    )


@platform_admin_required
@require_POST
@rate_limit_sensitive("webhook_retry", limit=25, window=60)
def webhook_retry(request, pk):
    get_object_or_404(WebhookEventLog, pk=pk)
    _, msg = retry_webhook_event(pk, request.user, request=request)
    messages.success(request, msg)
    return redirect("platform:webhook_detail", pk=pk)


@platform_admin_required
def audit_logs(request):
    action = (request.GET.get("action") or "").strip()
    admin_id = (request.GET.get("admin") or "").strip()
    qs = PlatformAuditLog.objects.select_related("admin_user").order_by("-created_at", "-id")
    if action:
        qs = qs.filter(action__icontains=action)
    if admin_id.isdigit():
        qs = qs.filter(admin_user_id=int(admin_id))

    page_obj = Paginator(qs, 30).get_page(request.GET.get("page"))
    operators = User.objects.filter(is_superuser=True, is_platform_operator=True) | User.objects.filter(
        is_superuser=True, shop__isnull=True
    )
    return render(
        request,
        "platform_admin/audit.html",
        {
            **_nav_ctx(request, "audit"),
            "page_obj": page_obj,
            "action_filter": action,
            "admin_id": admin_id,
            "operators": operators.distinct(),
        },
    )


@platform_admin_required
def platform_settings(request):
    cfg = PlatformConfig.get_solo()
    if request.method == "POST":
        act = request.POST.get("action") or "save"
        if act == "prune_logs":
            res = prune_old_logs(actor=request.user, request=request)
            messages.success(
                request,
                f"Pruned {res['errors_deleted']} resolved error(s) and {res['webhooks_deleted']} old webhook event(s).",
            )
            return redirect("platform:settings")

        before = {
            "platform_name": cfg.platform_name,
            "default_trial_days": cfg.default_trial_days,
            "log_retention_days": cfg.log_retention_days,
            "allow_impersonation_writes": cfg.allow_impersonation_writes,
        }
        cfg.platform_name = (request.POST.get("platform_name") or "AH POS SaaS").strip()[:120]
        cfg.support_email = (request.POST.get("support_email") or "support@ahpos.local").strip()[:254]
        try:
            cfg.default_trial_days = max(1, int(request.POST.get("default_trial_days") or 14))
            cfg.log_retention_days = max(7, int(request.POST.get("log_retention_days") or 90))
            cfg.impersonation_timeout_minutes = max(5, int(request.POST.get("impersonation_timeout_minutes") or 30))
        except ValueError:
            messages.error(request, "Enter valid numeric settings.")
            return redirect("platform:settings")
        cfg.default_currency = (request.POST.get("default_currency") or "INR").strip()[:10]
        cfg.allow_impersonation_writes = bool(request.POST.get("allow_impersonation_writes"))
        cfg.maintenance_mode = bool(request.POST.get("maintenance_mode"))
        cfg.save()

        log_platform_audit(
            request.user,
            action="platform.config_update",
            target_type="PlatformConfig",
            target_id="1",
            target_label=cfg.platform_name,
            before_data=before,
            after_data={
                "platform_name": cfg.platform_name,
                "default_trial_days": cfg.default_trial_days,
                "log_retention_days": cfg.log_retention_days,
                "allow_impersonation_writes": cfg.allow_impersonation_writes,
            },
            request=request,
        )
        messages.success(request, "Platform settings updated.")
        return redirect("platform:settings")

    return render(
        request,
        "platform_admin/settings.html",
        {**_nav_ctx(request, "settings"), "cfg": cfg},
    )
