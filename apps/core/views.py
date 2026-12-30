from datetime import timedelta
from decimal import Decimal
import math

from django.contrib.auth.decorators import login_required
from django.db.models import Count, DecimalField, ExpressionWrapper, F, Q, Sum, Value
from django.db.models.functions import Coalesce, TruncDate
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST
from django.views.generic import TemplateView

from apps.catalog.models import Product
from apps.parties.models import Customer
from apps.sales.models import Sale, SaleItem
from .mixins import ShopRequiredMixin

_PIE_COLORS = ("#4f46e5", "#10b981", "#f59e0b", "#06b6d4", "#ec4899", "#64748b")


def _growth_pct(current: Decimal, previous: Decimal):
    if previous <= 0:
        return None
    pct = ((current - previous) / previous) * Decimal("100")
    return round(float(pct), 1)


def _format_hour_short(hour: int) -> str:
    if hour == 0:
        return "12a"
    if hour < 12:
        return f"{hour}a"
    if hour == 12:
        return "12p"
    return f"{hour - 12}p"


def _store_q(store, prefix=""):
    from apps.tenants.models import Store
    return Store.scoped_q(store, prefix)


def _build_chart(shop, today, range_mode: str, store=None):
    sale_store_q = _store_q(store)
    if range_mode == "hours":
        now_local = timezone.localtime()
        day_start = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
        day_end = day_start + timedelta(days=1)
        by_hour = [Decimal("0.00")] * 24
        for s in Sale.objects.filter(
            sale_store_q, shop=shop, is_void=False, created_at__gte=day_start, created_at__lt=day_end
        ).only("created_at", "total"):
            hr = timezone.localtime(s.created_at).hour
            by_hour[hr] += s.total
        buckets = [
            {
                "label": _format_hour_short(h) if h % 3 == 0 else "",
                "sublabel": f"{h:02d}:00 – {h:02d}:59",
                "amount": by_hour[h],
            }
            for h in range(24)
        ]
        filter_kwargs = {"created_at__gte": day_start, "created_at__lt": day_end}
        start_date = today
    elif range_mode == "7":
        start_date = today - timedelta(days=6)
        days = [start_date + timedelta(days=i) for i in range(7)]
        by_day = {
            row["day"]: row["total"]
            for row in (
                Sale.objects.filter(sale_store_q, shop=shop, is_void=False, created_at__date__gte=start_date)
                .annotate(day=TruncDate("created_at"))
                .values("day")
                .annotate(total=Coalesce(Sum("total"), Decimal("0.00")))
            )
        }
        buckets = [
            {
                "label": d.strftime("%d %b"),
                "sublabel": d.strftime("%a, %d %b"),
                "amount": by_day.get(d, Decimal("0.00")),
            }
            for d in days
        ]
        filter_kwargs = {"created_at__date__gte": start_date}
    else:
        start_date = today - timedelta(days=27)
        by_day = {
            row["day"]: row["total"]
            for row in (
                Sale.objects.filter(sale_store_q, shop=shop, is_void=False, created_at__date__gte=start_date)
                .annotate(day=TruncDate("created_at"))
                .values("day")
                .annotate(total=Coalesce(Sum("total"), Decimal("0.00")))
            )
        }
        buckets = []
        for w in range(4):
            w_start = start_date + timedelta(days=w * 7)
            w_end = w_start + timedelta(days=6)
            w_total = sum(
                (by_day.get(w_start + timedelta(days=d), Decimal("0.00")) for d in range(7)),
                Decimal("0.00"),
            )
            buckets.append({
                "label": f"Week {w + 1}",
                "sublabel": f"{w_start.strftime('%d %b')} – {w_end.strftime('%d %b')}",
                "amount": w_total,
            })
        filter_kwargs = {"created_at__date__gte": start_date}

    width, height = 560, 170
    pad_x, pad_top, pad_bottom = 28, 18, 28
    plot_w = width - 2 * pad_x
    plot_h = height - pad_top - pad_bottom
    bottom_y = pad_top + plot_h
    max_val = max((b["amount"] for b in buckets), default=Decimal("0.00"))

    points = []
    step_x = plot_w / max(len(buckets) - 1, 1)
    for i, bucket in enumerate(buckets):
        x = round(pad_x + i * step_x, 1)
        ratio = float(bucket["amount"] / max_val) if max_val > 0 else 0.0
        y = round(bottom_y - ratio * plot_h, 1)
        points.append({
            "label": bucket["label"],
            "sublabel": bucket["sublabel"],
            "amount": f"{bucket['amount']:.2f}",
            "x": x,
            "y": y,
        })

    line_points = " ".join(f"{p['x']},{p['y']}" for p in points)
    area_points = (
        f"{points[0]['x']},{bottom_y} {line_points} {points[-1]['x']},{bottom_y}"
        if points else ""
    )
    return {
        "start_date": start_date,
        "filter_kwargs": filter_kwargs,
        "points": points,
        "line_points": line_points,
        "area_points": area_points,
        "bottom_y": bottom_y,
        "grid_lines": [
            {"y": round(pad_top + plot_h * frac, 1), "val": f"{(max_val * Decimal(str(1 - frac))):.0f}"}
            for frac in (0.0, 0.5, 1.0)
        ],
    }


def _pie_palette(primary: str, secondary: str) -> list[str]:
    p = primary or "#4f46e5"
    s = secondary or "#141a3a"
    candidates = [
        p,
        s,
        f"color-mix(in srgb, {p} 65%, white)",
        f"color-mix(in srgb, {s} 60%, white)",
        "#10b981",
        "#f59e0b",
    ]
    out = []
    for c in candidates:
        if c not in out:
            out.append(c)
    return out


def _build_category_pie(shop, item_filter_kwargs: dict, primary_color: str = "#4f46e5", secondary_color: str = "#141a3a", store=None):
    line_expr = ExpressionWrapper(F("qty") * F("price"), output_field=DecimalField())
    raw = list(
        SaleItem.objects.filter(_store_q(store, "sale__"), sale__shop=shop, sale__is_void=False, **item_filter_kwargs)
        .values(cat=Coalesce("product__category__name", Value("Uncategorized")))
        .annotate(revenue=Coalesce(Sum(line_expr), Decimal("0.00")))
        .order_by("-revenue")
    )
    raw = [r for r in raw if r["revenue"] > 0]
    total = sum((r["revenue"] for r in raw), Decimal("0.00"))
    if total <= 0:
        return {"total": "0.00", "slices": []}

    if len(raw) > 5:
        other_sum = sum((r["revenue"] for r in raw[5:]), Decimal("0.00"))
        raw = raw[:5] + [{"cat": "Other", "revenue": other_sum}]

    palette = _pie_palette(primary_color, secondary_color)
    cx, cy, r = 80.0, 80.0, 68.0
    angle = -math.pi / 2
    slices = []
    for idx, row in enumerate(raw):
        frac = float(row["revenue"] / total)
        sweep = frac * 2.0 * math.pi
        end_angle = angle + sweep
        x1 = cx + r * math.cos(angle)
        y1 = cy + r * math.sin(angle)
        x2 = cx + r * math.cos(end_angle)
        y2 = cy + r * math.sin(end_angle)
        large_arc = 1 if sweep > math.pi else 0
        path = f"M {cx:.2f} {cy:.2f} L {x1:.2f} {y1:.2f} A {r:.2f} {r:.2f} 0 {large_arc} 1 {x2:.2f} {y2:.2f} Z"
        slices.append({
            "name": row["cat"] or "Uncategorized",
            "revenue": f"{row['revenue']:.2f}",
            "pct": round(frac * 100, 1),
            "color": palette[idx % len(palette)],
            "path": path,
            "is_full": len(raw) == 1 or frac >= 0.9999,
        })
        angle = end_angle
    return {"total": f"{total:.2f}", "slices": slices}


class DashboardView(ShopRequiredMixin, TemplateView):
    template_name = "core/dashboard.html"

    def dispatch(self, request, *args, **kwargs):
        if (
            request.user.is_authenticated
            and getattr(request, "shop", None) is None
            and hasattr(request.user, "is_platform_admin")
            and request.user.is_platform_admin()
        ):
            return redirect("platform:overview")
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        shop = self.request.shop
        from apps.accounts.models import User
        can_view_financials = (
            self.request.user.role in (User.Role.OWNER, User.Role.ADMIN)
            or self.request.user.has_module_perm("reports")
        )
        today = timezone.localdate()
        yesterday = today - timedelta(days=1)
        raw_range = self.request.GET.get("range", "hours")
        if raw_range == "7":
            range_mode, range_days, period_label = "7", 7, "Last 7 days"
        elif raw_range == "30":
            range_mode, range_days, period_label = "30", 30, "Last 30 days"
        else:
            range_mode, range_days, period_label = "hours", 1, "Today (Hourly)"

        today_start = timezone.localtime().replace(hour=0, minute=0, second=0, microsecond=0)
        today_end = today_start + timedelta(days=1)
        yesterday_start = today_start - timedelta(days=1)

        from apps.tenants.models import Store
        active_store = getattr(self.request, "active_store", None) or Store.for_shop(shop)
        sale_store_q = _store_q(active_store)
        item_store_q = _store_q(active_store, "sale__")

        today_agg = Sale.objects.filter(
            sale_store_q, shop=shop, is_void=False, created_at__gte=today_start, created_at__lt=today_end
        ).aggregate(
            total=Coalesce(Sum("total"), Decimal("0.00")),
            orders=Count("id"),
        )
        yesterday_total = Sale.objects.filter(
            sale_store_q, shop=shop, is_void=False, created_at__gte=yesterday_start, created_at__lt=today_start
        ).aggregate(total=Coalesce(Sum("total"), Decimal("0.00")))["total"]

        chart = _build_chart(shop, today, range_mode, store=active_store)
        sale_filter = chart["filter_kwargs"]
        item_filter = {f"sale__{k}": v for k, v in sale_filter.items()}

        period_sales = Sale.objects.filter(sale_store_q, shop=shop, is_void=False, **sale_filter).aggregate(
            total=Coalesce(Sum("total"), Decimal("0.00")),
            orders=Count("id"),
        )
        period_total = period_sales["total"]
        period_orders = period_sales["orders"]
        avg_order = (
            (period_total / period_orders).quantize(Decimal("0.01"))
            if period_orders else Decimal("0.00")
        )

        customers_total = Customer.objects.filter(sale_store_q, shop=shop).count()
        customers_active = Customer.objects.filter(sale_store_q, shop=shop, is_active=True).count()

        products_qs = Product.objects.filter(shop=shop).active_only().for_store(active_store).with_stock(store=active_store)
        low_stock_qs = products_qs.filter(stock__lte=F("reorder_level")).order_by("stock", "name")
        low_stock_count = low_stock_qs.count()
        out_of_stock_count = products_qs.filter(stock__lte=0).count()

        line_expr = ExpressionWrapper(F("qty") * F("price"), output_field=DecimalField())
        top_products_raw = list(
            SaleItem.objects.filter(item_store_q, sale__shop=shop, sale__is_void=False, **item_filter)
            .values("product_id", "product__name", "product__sku")
            .annotate(
                qty_sold=Coalesce(Sum("qty"), Decimal("0.00")),
                revenue=Coalesce(Sum(line_expr), Decimal("0.00")),
            )
            .order_by("-revenue")[:5]
        )
        top_products = [
            {
                "id": row["product_id"],
                "name": row["product__name"],
                "sku": row["product__sku"],
                "qty_sold": row["qty_sold"],
                "revenue": f"{row['revenue']:.2f}",
                "pct": round(float((row["revenue"] / period_total) * 100)) if period_total > 0 else 0,
            }
            for row in top_products_raw
        ]

        top_customers_raw = list(
            Sale.objects.filter(sale_store_q, shop=shop, is_void=False, customer__isnull=False, **sale_filter)
            .values("customer_id", "customer__name", "customer__phone")
            .annotate(orders=Count("id"), spent=Coalesce(Sum("total"), Decimal("0.00")))
            .order_by("-spent")[:5]
        )
        top_customers = [
            {
                "id": row["customer_id"],
                "name": row["customer__name"],
                "phone": row["customer__phone"],
                "orders": row["orders"],
                "spent": f"{row['spent']:.2f}",
            }
            for row in top_customers_raw
        ]

        store_cfg = getattr(self.request, "store_settings", None)
        if store_cfg is None:
            from apps.settings_app.models import StoreSettings
            store_cfg = StoreSettings.for_store(active_store)
        chart_primary = (store_cfg.primary_color or "#4f46e5") if store_cfg else "#4f46e5"
        chart_secondary = (store_cfg.secondary_color or "#141a3a") if store_cfg else "#141a3a"
        category_pie = _build_category_pie(shop, item_filter, chart_primary, chart_secondary, store=active_store)

        recent_sales = (
            Sale.objects.filter(sale_store_q, shop=shop)
            .select_related("customer")
            .order_by("-id")[:5]
        )

        ctx.update({
            "can_view_financials": can_view_financials,
            "range_mode": range_mode,
            "range_days": range_days,
            "period_label": period_label,
            "today_sales": f"{today_agg['total']:.2f}" if can_view_financials else "0.00",
            "today_orders": today_agg["orders"] if can_view_financials else 0,
            "today_growth": _growth_pct(today_agg["total"], yesterday_total) if can_view_financials else None,
            "period_total": f"{period_total:.2f}" if can_view_financials else "0.00",
            "period_orders": period_orders if can_view_financials else 0,
            "avg_order": f"{avg_order:.2f}" if can_view_financials else "0.00",
            "customers_total": customers_total,
            "customers_active": customers_active,
            "low_stock_count": low_stock_count,
            "out_of_stock_count": out_of_stock_count,
            "low_stock_items": list(low_stock_qs[:5]),
            "top_products": top_products if can_view_financials else [],
            "top_customers": top_customers if can_view_financials else [],
            "category_pie": category_pie if can_view_financials else {"total": "0.00", "slices": []},
            "chart_primary": chart_primary,
            "chart_secondary": chart_secondary,
            "recent_sales": recent_sales if can_view_financials else [],
            "chart": chart if can_view_financials else {"points": [], "polyline": "", "area_path": "", "y_ticks": [], "labels": []},
        })
        return ctx


@login_required
def global_search(request):
    shop = getattr(request, "shop", None)
    if shop is None:
        return JsonResponse({"results": []})
    q = (request.GET.get("q") or "").strip()
    if len(q) < 1:
        return JsonResponse({"results": []})

    perms = request.user.effective_permissions()
    can_manage_prod = request.user.role != "cashier"
    results = []

    from apps.tenants.models import Store
    active_store = getattr(request, "active_store", None) or Store.for_shop(shop)
    store_q = _store_q(active_store)

    if perms.get("products"):
        prods = (
            Product.objects.filter(shop=shop)
            .alive()
            .for_store(active_store)
            .filter(Q(name__icontains=q) | Q(sku__icontains=q) | Q(barcode__icontains=q))
            .with_stock(store=active_store)
            .order_by("name")[:5]
        )
        for p in prods:
            results.append({
                "kind": "Product",
                "title": p.name,
                "subtitle": f"SKU {p.sku} · Stock {p.stock:g} · ₹{p.sell_price}",
                "url": reverse("product_edit", args=[p.pk]) if can_manage_prod else f"{reverse('products')}?q={p.sku}",
            })

    if perms.get("customers"):
        custs = (
            Customer.objects.filter(store_q, shop=shop)
            .filter(Q(name__icontains=q) | Q(phone__icontains=q) | Q(code__icontains=q))
            .order_by("name")[:4]
        )
        for c in custs:
            results.append({
                "kind": "Customer",
                "title": c.name,
                "subtitle": " · ".join(x for x in (c.code, c.phone, c.city) if x) or "Customer profile",
                "url": reverse("customers_edit", args=[c.pk]),
            })

    if perms.get("sales"):
        sales = (
            Sale.objects.filter(store_q, shop=shop)
            .filter(Q(invoice_no__icontains=q) | Q(customer__name__icontains=q))
            .select_related("customer")
            .order_by("-id")[:4]
        )
        for s in sales:
            results.append({
                "kind": "Invoice",
                "title": s.invoice_no,
                "subtitle": f"{s.customer.name if s.customer else 'Walk-in'} · ₹{s.total}",
                "url": reverse("sale_detail", args=[s.pk]),
            })

    return JsonResponse({"results": results})


@login_required
@require_POST
def global_store_switch(request):
    shop = getattr(request, "shop", None)
    if shop is None:
        return JsonResponse({"error": "No shop associated."}, status=403)
    from apps.tenants.models import Store
    store_id = request.POST.get("store_id")
    store = get_object_or_404(Store, pk=store_id, shop=shop, is_active=True)
    if not request.user.can_access_all_branches() and store.pk != request.user.store_id:
        return JsonResponse({"error": "You only have access to your assigned branch."}, status=403)
    request.session["active_store_id"] = store.pk
    return JsonResponse({"message": f"Switched to {store.name}.", "store_id": store.pk, "store_name": store.name})
