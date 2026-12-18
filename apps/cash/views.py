import csv
from datetime import date
import json

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from apps.accounts.models import User
from apps.sales.models import Sale
from apps.settings_app.entitlements import require_entitlement, shop_entitlements
from apps.settings_app.models import ShopSettings, StoreSettings
from apps.settings_app.permissions import PlanLimitError, require_module
from apps.tenants.models import Store
from .models import CashMovement, CashShift, ShiftClosing
from .pdf_cash import build_cash_report_pdf
from .services import (
    CASH_IN_REASONS,
    CASH_OUT_REASONS,
    CashError,
    active_shift_for_checkout,
    adjust_opening_float,
    begin_shift_closing,
    build_cashier_audit,
    calculate_shift_summary,
    close_shift,
    get_denominations_config,
    open_shift,
    record_movement,
    reopen_shift,
    reverse_movement,
    review_closing,
)


def _active_store(request) -> Store:
    return getattr(request, "active_store", None) or Store.for_shop(request.shop)


def _can_audit(user: User) -> bool:
    return user.role in (User.Role.OWNER, User.Role.ADMIN, User.Role.MANAGER) or user.has_module_perm("cash_audit")


def _can_reopen(user: User) -> bool:
    return user.role in (User.Role.OWNER, User.Role.ADMIN) or user.has_module_perm("cash_reopen")


def _require_shift_access(request, shift: CashShift):
    if shift.shop_id != request.shop.pk:
        raise PermissionDenied
    if shift.cashier_id != request.user.pk and not _can_audit(request.user):
        raise PermissionDenied("You can only view your own cash shifts.")


def _parse_date(val: str):
    if not val:
        return None
    try:
        return date.fromisoformat(val.strip())
    except ValueError:
        return None


def _filtered_closings(request, shop):
    qs = ShiftClosing.objects.filter(shop=shop).select_related("shift", "shift__store", "shift__cashier", "closed_by", "reviewed_by")
    store_id = request.GET.get("store")
    cashier_id = request.GET.get("cashier")
    status = request.GET.get("status")
    from_date = _parse_date(request.GET.get("from", ""))
    to_date = _parse_date(request.GET.get("to", ""))
    if store_id:
        qs = qs.filter(shift__store_id=store_id)
    if cashier_id:
        qs = qs.filter(shift__cashier_id=cashier_id)
    if status in ("approved", "requires_review", "reviewed"):
        qs = qs.filter(review_status=status)
    elif status in ("short", "over", "balanced"):
        qs = qs.filter(variance_status=status)
    if from_date:
        qs = qs.filter(closed_at__date__gte=from_date)
    if to_date:
        qs = qs.filter(closed_at__date__lte=to_date)
    return qs


@login_required
def cash_dashboard(request):
    require_module(request, "cash_management")
    shop = request.shop
    store = _active_store(request)
    store_cfg = getattr(request, "store_settings", None) or StoreSettings.for_store(store)
    entitlements = shop_entitlements(shop)

    active_shift = active_shift_for_checkout(shop, store, request.user)
    summary = calculate_shift_summary(active_shift) if active_shift else None

    recent_cash_in = []
    recent_cash_out = []
    recent_refunds = []
    recent_sales = []
    all_movements = []
    audit_logs = []
    if active_shift:
        all_movements = list(active_shift.movements.select_related("created_by", "reference_sale")[:40])
        recent_cash_in = [m for m in all_movements if m.movement_type in ("cash_in", "credit_receipt")][:6]
        recent_cash_out = [m for m in all_movements if m.movement_type in ("cash_out", "cash_paid_out")][:6]
        recent_refunds = [m for m in all_movements if m.movement_type == "cash_refund"][:6]
        recent_sales = list(
            Sale.objects.filter(shop=shop, shift=active_shift).select_related("customer").prefetch_related("payments").order_by("-id")[:10]
        )
        audit_logs = list(active_shift.audit_logs.select_related("user")[:20])

    # Latest closed shift in store for quick review / Requires Review status indicator
    last_closing = (
        ShiftClosing.objects.filter(shop=shop, shift__store=store)
        .select_related("shift", "shift__cashier")
        .first()
    )
    pending_review_count = ShiftClosing.objects.filter(
        shop=shop, review_status=ShiftClosing.ReviewStatus.REQUIRES_REVIEW
    ).count()

    return render(
        request,
        "cash/dashboard.html",
        {
            "store": store,
            "store_cfg": store_cfg,
            "entitlements": entitlements,
            "can_audit": _can_audit(request.user),
            "can_reopen": _can_reopen(request.user),
            "active_shift": active_shift,
            "summary": summary,
            "all_movements": all_movements,
            "recent_cash_in": recent_cash_in,
            "recent_cash_out": recent_cash_out,
            "recent_refunds": recent_refunds,
            "recent_sales": recent_sales,
            "audit_logs": audit_logs,
            "last_closing": last_closing,
            "pending_review_count": pending_review_count,
            "cash_in_reasons": CASH_IN_REASONS,
            "cash_out_reasons": CASH_OUT_REASONS,
        },
    )


@login_required
def cash_shift_open(request):
    require_module(request, "cash_management")
    shop = request.shop
    store = _active_store(request)
    store_cfg = getattr(request, "store_settings", None) or StoreSettings.for_store(store)
    can_pick_cashier = _can_audit(request.user)
    staff = list(User.objects.filter(shop=shop, is_active=True).order_by("first_name", "username")) if can_pick_cashier else []
    denoms = get_denominations_config(store_cfg)

    error = ""
    if request.method == "POST":
        cashier = request.user
        if can_pick_cashier and request.POST.get("cashier_id"):
            cashier = get_object_or_404(User, pk=request.POST.get("cashier_id"), shop=shop, is_active=True)

        denom_counts = {}
        if request.POST.get("use_denominations") == "1":
            for idx, d in enumerate(denoms):
                key = f"{d['kind']}:{d['value']}"
                denom_counts[key] = request.POST.get(f"denom_{idx}", "0")

        try:
            shift = open_shift(
                shop,
                store,
                request.user,
                cashier=cashier,
                opening_float=request.POST.get("opening_float") or 0,
                denominations=denom_counts,
                notes=request.POST.get("opening_notes", ""),
            )
            return redirect("cash_shift_detail", pk=shift.pk)
        except CashError as e:
            error = str(e)

    return render(
        request,
        "cash/open.html",
        {
            "store": store,
            "store_cfg": store_cfg,
            "can_pick_cashier": can_pick_cashier,
            "staff": staff,
            "denoms": [
                {"idx": i, "kind": d["kind"], "label": d["label"], "value": f"{d['value']:.2f}"}
                for i, d in enumerate(denoms)
            ],
            "error": error,
        },
    )


@login_required
def cash_history(request):
    require_module(request, "cash_management")
    shop = request.shop
    store = _active_store(request)
    qs = CashShift.objects.filter(shop=shop).select_related("store", "cashier", "closing")
    if not _can_audit(request.user):
        qs = qs.filter(cashier=request.user, store=store)
    return render(
        request,
        "cash/history.html",
        {
            "shifts": qs[:100],
            "can_audit": _can_audit(request.user),
            "entitlements": shop_entitlements(shop),
        },
    )


@login_required
def cash_shift_detail(request, pk):
    require_module(request, "cash_management")
    shift = get_object_or_404(
        CashShift.objects.select_related("store", "cashier", "opened_by"), pk=pk, shop=request.shop
    )
    _require_shift_access(request, shift)
    store_cfg = StoreSettings.for_store(shift.store)
    summary = calculate_shift_summary(shift)
    closing = getattr(shift, "closing", None)
    denominations = list(closing.denominations.all()) if closing else []
    movements = list(shift.movements.select_related("created_by", "reference_sale"))
    sales = list(Sale.objects.filter(shop=request.shop, shift=shift).select_related("customer").prefetch_related("payments").order_by("-id")[:50])
    audit_logs = list(shift.audit_logs.select_related("user"))

    return render(
        request,
        "cash/detail.html",
        {
            "shift": shift,
            "store_cfg": store_cfg,
            "summary": summary,
            "closing": closing,
            "denominations": denominations,
            "movements": movements,
            "sales": sales,
            "audit_logs": audit_logs,
            "can_audit": _can_audit(request.user),
            "can_reopen": _can_reopen(request.user),
            "entitlements": shop_entitlements(request.shop),
            "cash_in_reasons": CASH_IN_REASONS,
            "cash_out_reasons": CASH_OUT_REASONS,
            "error": request.GET.get("error", ""),
            "msg": request.GET.get("msg", ""),
        },
    )


@login_required
@require_POST
def cash_record_movement(request, pk):
    require_module(request, "cash_management")
    shift = get_object_or_404(CashShift, pk=pk, shop=request.shop)
    _require_shift_access(request, shift)

    if request.content_type == "application/json":
        try:
            payload = json.loads(request.body)
        except json.JSONDecodeError:
            return JsonResponse({"error": "Invalid JSON payload."}, status=400)
        mtype = payload.get("movement_type", "")
        amount = payload.get("amount")
        reason = payload.get("reason", "")
        custom_reason = payload.get("custom_reason", "")
        notes = payload.get("notes", "")
    else:
        mtype = request.POST.get("movement_type", "")
        amount = request.POST.get("amount")
        reason = request.POST.get("reason", "")
        custom_reason = request.POST.get("custom_reason", "")
        notes = request.POST.get("notes", "")

    eff_reason = (custom_reason or "").strip() if reason == "Other" else (reason or custom_reason)
    try:
        mv = record_movement(
            request.shop,
            shift,
            request.user,
            movement_type=mtype,
            amount=amount,
            reason=eff_reason,
            notes=notes,
        )
    except CashError as e:
        if request.content_type == "application/json":
            return JsonResponse({"error": str(e)}, status=400)
        return redirect(f"{shift.pk and request.META.get('HTTP_REFERER', '/cash/')}?error={e}")

    if request.content_type == "application/json":
        summary = calculate_shift_summary(shift)
        return JsonResponse({
            "message": f"Recorded {mv.get_movement_type_display()} ({mv.reference_no}).",
            "expected_cash": f"{summary['expected_cash']:.2f}",
        })
    return redirect("cash_shift_detail", pk=shift.pk)


@login_required
@require_POST
def cash_reverse_movement(request, pk):
    require_module(request, "cash_management")
    mv = get_object_or_404(CashMovement, pk=pk, shop=request.shop)
    try:
        reverse_movement(request.shop, mv.pk, request.user, request.POST.get("reason", ""))
    except CashError as e:
        return redirect(f"/cash/{mv.shift_id}/?error={e}")
    return redirect("cash_shift_detail", pk=mv.shift_id)


@login_required
@require_POST
def cash_adjust_opening(request, pk):
    require_module(request, "cash_management")
    try:
        require_entitlement(request.shop, "cash_reopen")
    except PlanLimitError as e:
        return redirect(f"/cash/{pk}/?error={e}")
    try:
        adjust_opening_float(
            request.shop,
            pk,
            request.user,
            request.POST.get("opening_float"),
            request.POST.get("reason", ""),
        )
    except CashError as e:
        return redirect(f"/cash/{pk}/?error={e}")
    return redirect("cash_shift_detail", pk=pk)


@login_required
def cash_shift_close(request, pk):
    require_module(request, "cash_management")
    shift = get_object_or_404(CashShift.objects.select_related("store", "cashier"), pk=pk, shop=request.shop)
    _require_shift_access(request, shift)
    if shift.status == CashShift.Status.CLOSED:
        return redirect("cash_shift_report", pk=shift.pk)

    store_cfg = StoreSettings.for_store(shift.store)
    denoms = get_denominations_config(store_cfg)
    error = ""

    if request.method == "POST":
        denom_counts = {}
        for idx, d in enumerate(denoms):
            key = f"{d['kind']}:{d['value']}"
            denom_counts[key] = request.POST.get(f"denom_{idx}", "0")

        try:
            close_shift(
                request.shop,
                shift.pk,
                request.user,
                denominations=denom_counts,
                counted_cash=request.POST.get("counted_cash"),
                closing_notes=request.POST.get("closing_notes", ""),
                variance_reason=request.POST.get("variance_reason", ""),
            )
            return redirect("cash_shift_report", pk=shift.pk)
        except CashError as e:
            error = str(e)
    else:
        try:
            shift = begin_shift_closing(request.shop, shift.pk, request.user)
        except CashError as e:
            error = str(e)

    summary = calculate_shift_summary(shift)
    return render(
        request,
        "cash/close.html",
        {
            "shift": shift,
            "store_cfg": store_cfg,
            "summary": summary,
            "denoms": [
                {"idx": i, "kind": d["kind"], "label": d["label"], "value": f"{d['value']:.2f}"}
                for i, d in enumerate(denoms)
            ],
            "error": error,
        },
    )


@login_required
def cash_shift_report(request, pk):
    require_module(request, "cash_management")
    shift = get_object_or_404(CashShift.objects.select_related("store", "cashier"), pk=pk, shop=request.shop)
    _require_shift_access(request, shift)
    closing = get_object_or_404(ShiftClosing, shift=shift, shop=request.shop)
    denominations = list(closing.denominations.all())
    movements = list(shift.movements.select_related("created_by"))
    summary = calculate_shift_summary(shift)

    if request.GET.get("format") == "pdf":
        sum_rows = [
            ("Shift", f"{shift.shift_code} · {shift.store.name}"),
            ("Cashier", shift.cashier.get_full_name() or shift.cashier.username),
            ("Opened At", timezone.localtime(shift.opened_at).strftime("%d %b %Y %H:%M")),
            ("Closed At", timezone.localtime(closing.closed_at).strftime("%d %b %Y %H:%M")),
            ("Opening Float", f"Rs.{closing.opening_float}"),
            ("Cash Sales", f"Rs.{closing.cash_sales}"),
            ("Cash In", f"Rs.{closing.cash_in}"),
            ("Other Cash Receipts", f"Rs.{closing.credit_receipts}"),
            ("Cash Refunds", f"Rs.{closing.cash_refunds}"),
            ("Cash Out", f"Rs.{closing.cash_out + closing.cash_paid_out}"),
            ("Expected Drawer Cash", f"Rs.{closing.expected_cash}"),
            ("Counted Physical Cash", f"Rs.{closing.counted_cash}"),
            ("Variance", f"Rs.{closing.variance} ({closing.get_variance_status_display()})"),
            ("Non-Cash Sales", f"Rs.{closing.non_cash_sales}"),
        ]
        headers = ["Denomination", "Type", "Quantity", "Subtotal"]
        rows = [[d.label, d.get_kind_display(), str(d.quantity), f"Rs.{d.subtotal}"] for d in denominations if d.quantity > 0]
        pdf = build_cash_report_pdf(
            f"EOD Cash Shift Report - {shift.shift_code}",
            f"{request.shop.name} · {shift.store.name}",
            sum_rows,
            headers,
            rows,
        )
        resp = HttpResponse(pdf, content_type="application/pdf")
        resp["Content-Disposition"] = f'attachment; filename="{shift.shift_code}-eod.pdf"'
        return resp

    return render(
        request,
        "cash/report.html",
        {
            "shift": shift,
            "closing": closing,
            "denominations": denominations,
            "movements": movements,
            "summary": summary,
            "can_audit": _can_audit(request.user),
            "can_reopen": _can_reopen(request.user),
            "entitlements": shop_entitlements(request.shop),
        },
    )


@login_required
def cash_audit(request):
    require_module(request, "cash_management")
    if not _can_audit(request.user):
        raise PermissionDenied("Manager, admin, or owner access required for cashier audit.")
    try:
        require_entitlement(request.shop, "cash_audit")
    except PlanLimitError as e:
        return render(
            request,
            "cash/audit_locked.html",
            {"error": str(e), "entitlements": shop_entitlements(request.shop)},
            status=403,
        )

    shop = request.shop
    open_shifts = list(
        CashShift.objects.filter(shop=shop, status__in=(CashShift.Status.OPEN, CashShift.Status.CLOSING))
        .select_related("store", "cashier")
        .order_by("-opened_at")
    )
    open_rows = [{"shift": s, "summary": calculate_shift_summary(s)} for s in open_shifts]

    closings_qs = _filtered_closings(request, shop)
    closings = list(closings_qs[:100])
    cashier_stats = build_cashier_audit(shop, closings_qs)

    stores = list(Store.objects.filter(shop=shop, is_active=True))
    staff = list(User.objects.filter(shop=shop, is_active=True).order_by("first_name", "username"))

    return render(
        request,
        "cash/audit.html",
        {
            "open_rows": open_rows,
            "closings": closings,
            "cashier_stats": cashier_stats,
            "stores": stores,
            "staff": staff,
            "filters": {
                "store": request.GET.get("store", ""),
                "cashier": request.GET.get("cashier", ""),
                "status": request.GET.get("status", ""),
                "from": request.GET.get("from", ""),
                "to": request.GET.get("to", ""),
            },
            "can_reopen": _can_reopen(request.user),
            "entitlements": shop_entitlements(shop),
        },
    )


@login_required
@require_POST
def cash_review_closing(request, pk):
    require_module(request, "cash_management")
    if not _can_audit(request.user):
        raise PermissionDenied
    try:
        require_entitlement(request.shop, "cash_audit")
    except PlanLimitError as e:
        return HttpResponse(str(e), status=403)
    review_closing(request.shop, pk, request.user, request.POST.get("review_notes", ""))
    return redirect(request.META.get("HTTP_REFERER") or "cash_audit")


@login_required
@require_POST
def cash_reopen_shift(request, pk):
    require_module(request, "cash_management")
    if not _can_reopen(request.user):
        raise PermissionDenied
    try:
        require_entitlement(request.shop, "cash_reopen")
    except PlanLimitError as e:
        return redirect(f"/cash/{pk}/?error={e}")
    try:
        reopen_shift(request.shop, pk, request.user, request.POST.get("reason", ""))
    except CashError as e:
        return redirect(f"/cash/{pk}/?error={e}")
    return redirect("cash_shift_detail", pk=pk)


@login_required
def cash_export_csv(request):
    require_module(request, "cash_management")
    if not _can_audit(request.user):
        raise PermissionDenied
    try:
        require_entitlement(request.shop, "cash_audit")
    except PlanLimitError as e:
        return HttpResponse(str(e), status=403)

    closings = _filtered_closings(request, request.shop)
    resp = HttpResponse(content_type="text/csv; charset=utf-8")
    resp["Content-Disposition"] = 'attachment; filename="cash-shift-audit.csv"'
    writer = csv.writer(resp)
    writer.writerow([
        "Shift", "Store", "Cashier", "Closed At", "Opening Float",
        "Cash Sales", "Cash In", "Cash Out", "Refunds", "Expected", "Counted",
        "Variance", "Status", "Review Status", "Explanation",
    ])
    for cl in closings:
        writer.writerow([
            cl.shift.shift_code,
            cl.shift.store.name,
            cl.shift.cashier.get_full_name() or cl.shift.cashier.username,
            timezone.localtime(cl.closed_at).strftime("%Y-%m-%d %H:%M"),
            cl.opening_float,
            cl.cash_sales,
            cl.cash_in,
            cl.cash_out + cl.cash_paid_out,
            cl.cash_refunds,
            cl.expected_cash,
            cl.counted_cash,
            cl.variance,
            cl.get_variance_status_display(),
            cl.get_review_status_display(),
            cl.variance_reason or cl.closing_notes,
        ])
    return resp


@login_required
def cash_export_pdf(request):
    require_module(request, "cash_management")
    if not _can_audit(request.user):
        raise PermissionDenied
    try:
        require_entitlement(request.shop, "cash_audit")
    except PlanLimitError as e:
        return HttpResponse(str(e), status=403)

    closings = list(_filtered_closings(request, request.shop)[:80])
    cashier_stats = build_cashier_audit(request.shop, _filtered_closings(request, request.shop))
    summary = [
        ("Closed Shifts Audited", str(len(closings))),
        ("Total Counted Cash", f"Rs.{sum(c.counted_cash for c in closings):.2f}"),
        ("Cashiers Audited", str(len(cashier_stats))),
    ]
    headers = ["Shift", "Cashier", "Expected", "Counted", "Variance", "Status"]
    rows = [
        [
            cl.shift.shift_code,
            cl.shift.cashier.username,
            f"Rs.{cl.expected_cash}",
            f"Rs.{cl.counted_cash}",
            f"Rs.{cl.variance}",
            cl.get_variance_status_display(),
        ]
        for cl in closings
    ]
    pdf = build_cash_report_pdf("Cashier-Wise Cash Audit Report", request.shop.name, summary, headers, rows)
    resp = HttpResponse(pdf, content_type="application/pdf")
    resp["Content-Disposition"] = 'attachment; filename="cashier-cash-audit.pdf"'
    return resp
