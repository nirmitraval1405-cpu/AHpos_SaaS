from datetime import timedelta
from decimal import Decimal
import json

from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import F, Q
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from apps.purchases.models import Purchase
from apps.settings_app.entitlements import require_entitlement, shop_entitlements
from apps.settings_app.models import ShopSettings, StoreSettings
from apps.settings_app.permissions import PlanLimitError, require_module
from apps.tenants.models import Store
from .barcode import (
    barcode_layout_metrics,
    generate_unique_barcode,
    render_barcode_png_data_url,
    render_barcode_svg,
    validate_barcode,
)
from .models import Brand, Category, LabelTemplate, Product
from .pdf_labels import build_labels_pdf

SIZE_PRESETS = {
    "25x15": {"label": "25mm × 15mm", "width_mm": 25, "height_mm": 15, "cols": 6, "rows": 14},
    "38x25": {"label": "38mm × 25mm", "width_mm": 38, "height_mm": 25, "cols": 4, "rows": 10},
    "40x30": {"label": "40mm × 30mm (2-inch)", "width_mm": 40, "height_mm": 30, "cols": 4, "rows": 8},
    "50x25": {"label": "50mm × 25mm", "width_mm": 50, "height_mm": 25, "cols": 3, "rows": 10},
    "50x30": {"label": "50mm × 30mm (2-inch)", "width_mm": 50, "height_mm": 30, "cols": 3, "rows": 8},
    "60x40": {"label": "60mm × 40mm", "width_mm": 60, "height_mm": 40, "cols": 3, "rows": 6},
    "75x50": {"label": "75mm × 50mm", "width_mm": 75, "height_mm": 50, "cols": 2, "rows": 5},
    "custom": {"label": "Custom", "width_mm": 50, "height_mm": 30, "cols": 3, "rows": 8},
}

PRESET_TEMPLATES = {
    "standard": {
        "name": "Standard Barcode Label",
        "show_store_name": False, "show_store_logo": False, "show_product_name": True,
        "show_sku": True, "show_barcode": True, "show_sell_price": False, "show_mrp": False,
        "show_discount_pct": False, "show_discount_amt": False, "show_weight": False,
        "show_variant": False, "show_colour": False, "show_size": False, "show_gst": False,
    },
    "price_tag": {
        "name": "Product Price Tag",
        "show_store_name": False, "show_store_logo": False, "show_product_name": True,
        "show_sku": False, "show_barcode": True, "show_sell_price": True, "show_mrp": True,
        "show_discount_pct": True, "show_discount_amt": False, "show_weight": False,
        "show_variant": False, "show_colour": False, "show_size": False, "show_gst": False,
    },
    "premium": {
        "name": "Premium Retail Label",
        "show_store_name": True, "show_store_logo": True, "show_product_name": True,
        "show_sku": False, "show_barcode": True, "show_sell_price": True, "show_mrp": True,
        "show_discount_pct": False, "show_discount_amt": False, "show_weight": False,
        "show_variant": True, "show_colour": False, "show_size": False, "show_gst": False,
    },
    "minimal": {
        "name": "Minimal Barcode Sticker",
        "show_store_name": False, "show_store_logo": False, "show_product_name": False,
        "show_sku": True, "show_barcode": True, "show_sell_price": True, "show_mrp": False,
        "show_discount_pct": False, "show_discount_amt": False, "show_weight": False,
        "show_variant": False, "show_colour": False, "show_size": False, "show_gst": False,
    },
    "custom": {
        "name": "Custom Label",
    },
}


def _default_config(store_cfg: StoreSettings) -> dict:
    preset_key = store_cfg.default_label_size if store_cfg.default_label_size in SIZE_PRESETS else "50x30"
    dim = SIZE_PRESETS[preset_key]
    base = {
        "template_key": "price_tag",
        "barcode_type": store_cfg.default_barcode_type or "ean13",
        "show_barcode_number": True,
        "size_preset": preset_key,
        "width_mm": dim["width_mm"],
        "height_mm": dim["height_mm"],
        "gap_x_mm": 3,
        "gap_y_mm": 3,
        "cols": dim["cols"],
        "rows": dim["rows"],
        "margin_mm": 6,
        "orientation": "portrait",
        "paper_type": "a4",
        "font_size": "md",
        "printer_dpi": 203,
        "print_density": 7,
        "print_speed": 3,
        "gap_mm": 2,
        "print_method": "browser",
        "barcode_width_mm": 0,
        "barcode_height_mm": 9.0,
        "barcode_scale_pct": 100,
        "quiet_left_mm": 2.5,
        "quiet_right_mm": 2.5,
        "barcode_text_pt": 6.8,
        **{k: v for k, v in PRESET_TEMPLATES["price_tag"].items() if k != "name"},
    }
    if isinstance(store_cfg.label_config, dict):
        saved = {k: v for k, v in store_cfg.label_config.items() if k != "printer_profiles"}
        base.update(saved)
    return base


def _clean_barcode_config(raw: dict, base_cfg: dict) -> tuple[dict, str]:
    """Validate and normalize numeric barcode & label dimensions against physical bounds."""
    cfg = dict(base_cfg)
    cfg.update({k: v for k, v in (raw or {}).items() if k != "printer_profiles"})

    def fnum(val, default, lo, hi, label):
        if val in ("", None):
            return default
        try:
            num = float(val)
        except (TypeError, ValueError):
            raise ValueError(f"{label} must be a valid number.")
        if num < lo or num > hi:
            raise ValueError(f"{label} must be between {lo:g} and {hi:g}.")
        return num

    cfg["width_mm"] = fnum(cfg.get("width_mm"), 50.0, 15.0, 200.0, "Label Width (mm)")
    cfg["height_mm"] = fnum(cfg.get("height_mm"), 30.0, 10.0, 200.0, "Label Height (mm)")
    bw_raw = cfg.get("barcode_width_mm")
    bw = 0.0 if bw_raw in ("", None, 0, "0") else fnum(bw_raw, 0.0, 12.0, 200.0, "Barcode Width (mm)")
    cfg["barcode_width_mm"] = bw
    cfg["barcode_height_mm"] = fnum(cfg.get("barcode_height_mm"), 9.0, 4.0, 80.0, "Barcode Height (mm)")
    cfg["barcode_scale_pct"] = fnum(cfg.get("barcode_scale_pct"), 100.0, 50.0, 150.0, "Barcode Scale (%)")
    cfg["quiet_left_mm"] = fnum(cfg.get("quiet_left_mm"), 2.5, 0.5, 25.0, "Left Quiet Zone (mm)")
    cfg["quiet_right_mm"] = fnum(cfg.get("quiet_right_mm"), 2.5, 0.5, 25.0, "Right Quiet Zone (mm)")
    cfg["barcode_text_pt"] = fnum(cfg.get("barcode_text_pt"), 6.8, 5.0, 14.0, "Barcode Text Font Size (pt)")
    cfg["printer_dpi"] = 300 if int(fnum(cfg.get("printer_dpi"), 203, 150, 600, "Printer DPI")) >= 280 else 203
    cfg["print_density"] = int(fnum(cfg.get("print_density"), 7, 1, 15, "Print Density"))
    cfg["print_speed"] = int(fnum(cfg.get("print_speed"), 3, 1, 5, "Print Speed"))
    cfg["gap_mm"] = fnum(cfg.get("gap_mm"), 2.0, 0.0, 10.0, "Label Gap (mm)")
    if cfg.get("barcode_type") not in ("code128", "ean13", "ean8", "upc_a", "qr"):
        cfg["barcode_type"] = "code128"

    eff_target_w = bw * (cfg["barcode_scale_pct"] / 100.0) if bw > 0 else cfg["width_mm"]
    if (cfg["quiet_left_mm"] + cfg["quiet_right_mm"]) >= eff_target_w:
        return cfg, "Left + Right quiet zones must be smaller than the barcode/label width."
    return cfg, ""


def _serialize_product(p: Product, default_qty: int = 0, rec_tag: str = "") -> dict:
    disc_pct = ""
    disc_amt = ""
    if p.mrp and p.mrp > p.sell_price:
        saved = (p.mrp - p.sell_price).quantize(Decimal("0.01"))
        pct = ((saved / p.mrp) * Decimal("100")).quantize(Decimal("1"))
        disc_amt = f"{saved:.2f}"
        disc_pct = str(pct)
    if not rec_tag:
        if not p.barcode and p.stock > 0:
            rec_tag = "Missing barcode"
        elif p.created_at >= timezone.now() - timedelta(days=7):
            rec_tag = "New arrival"
        elif 0 < p.stock <= p.reorder_level:
            rec_tag = "Low stock"
        elif p.stock > 0:
            rec_tag = "In stock"
    return {
        "id": p.pk,
        "name": p.name,
        "sku": p.sku,
        "barcode": p.barcode,
        "category_id": p.category_id,
        "category": p.category.name if p.category else "",
        "brand": p.brand,
        "product_group": p.product_group,
        "variant": p.variant,
        "colour": p.colour,
        "size": p.size,
        "weight": p.weight,
        "image_url": p.image.url if p.image else "",
        "sell_price": f"{p.sell_price:.2f}",
        "mrp": f"{p.mrp:.2f}" if p.mrp is not None else "",
        "discount_pct": disc_pct,
        "discount_amt": disc_amt,
        "gst_rate": f"{p.gst_rate:.2f}",
        "stock": float(p.stock),
        "reorder_level": float(p.reorder_level),
        "is_recent": p.created_at >= timezone.now() - timedelta(days=7),
        "rec_tag": rec_tag,
        "selected": default_qty > 0,
        "qty": default_qty or 1,
    }


def _recommended_products_qs(shop, store):
    """Fetch a lightweight set of up to 12 high-priority products for label printing."""
    base = (
        Product.objects.filter(shop=shop, is_active=True)
        .alive()
        .for_store(store)
        .with_stock(store=store)
        .select_related("category")
    )
    # Prioritize recently added items, items missing barcodes with stock, and top in-stock items
    return base.order_by("-stock", "-created_at", "name")[:12]


@login_required
def barcode_labels(request):
    require_module(request, "barcode_view")
    shop = request.shop
    store = getattr(request, "active_store", None) or Store.for_shop(shop)
    store_cfg = getattr(request, "store_settings", None) or StoreSettings.for_store(store)
    shop_cfg = getattr(request, "shop_settings", None) or ShopSettings.for_shop(shop)

    pre_qty: dict[int, int] = {}
    purchase_id = request.GET.get("purchase")
    category_id = request.GET.get("category")
    product_id = request.GET.get("product")
    ids_param = (request.GET.get("ids") or "").strip()
    pre_ids = {int(x) for x in ids_param.split(",") if x.strip().isdigit()}
    recent_only = request.GET.get("recent") == "1"
    preselect_product_id = None

    base_qs = (
        Product.objects.filter(shop=shop)
        .alive()
        .for_store(store)
        .with_stock(store=store)
        .select_related("category")
    )
    total_catalog_count = Product.objects.filter(shop=shop, is_deleted=False).for_store(store).count()

    if purchase_id:
        purchase = get_object_or_404(Purchase.objects.prefetch_related("items"), pk=purchase_id, shop=shop)
        for item in purchase.items.all():
            pre_qty[item.product_id] = pre_qty.get(item.product_id, 0) + max(1, int(item.qty))

    has_explicit_filter = bool(purchase_id or category_id or product_id or pre_ids or recent_only)
    if has_explicit_filter:
        q_filter = Q()
        if pre_qty:
            q_filter |= Q(pk__in=pre_qty.keys())
        if product_id and str(product_id).isdigit():
            q_filter |= Q(pk=int(product_id))
        if pre_ids:
            q_filter |= Q(pk__in=pre_ids)
        if category_id and str(category_id).isdigit():
            q_filter |= Q(category_id=int(category_id))
        if recent_only:
            q_filter |= Q(created_at__gte=timezone.now() - timedelta(days=7))
        products_qs = base_qs.filter(q_filter).order_by("name")[:100]
    else:
        # Zero-load initial state: load products only when user searches or clicks a recommendation.
        products_qs = ()

    products_data = []
    for p in products_qs:
        qty = pre_qty.get(p.pk, 0)
        if product_id and str(p.pk) == str(product_id):
            qty = max(qty, 1)
            preselect_product_id = p.pk
        elif p.pk in pre_ids:
            qty = max(qty, 1)
            if preselect_product_id is None:
                preselect_product_id = p.pk
        elif category_id and str(p.category_id or "") == str(category_id):
            qty = max(qty, 1)
        elif recent_only and p.created_at >= timezone.now() - timedelta(days=7):
            qty = max(qty, 1)
        products_data.append(_serialize_product(p, qty))

    brands = set(Brand.objects.filter(shop=shop).values_list("name", flat=True))
    brands.update(
        Product.objects.filter(shop=shop, is_deleted=False).exclude(brand="").values_list("brand", flat=True).distinct()[:100]
    )
    groups = set(
        Product.objects.filter(shop=shop, is_deleted=False).exclude(product_group="").values_list("product_group", flat=True).distinct()[:100]
    )

    saved_templates = list(
        LabelTemplate.objects.filter(shop=shop)
        .filter(Q(store=store) | Q(store__isnull=True))
        .values("id", "name", "config", "store_id")
    )
    printer_profiles = {}
    if isinstance(store_cfg.label_config, dict) and isinstance(store_cfg.label_config.get("printer_profiles"), dict):
        printer_profiles = store_cfg.label_config["printer_profiles"]

    base_default_cfg = _default_config(store_cfg)
    active_profile_key = (request.GET.get("profile") or request.COOKIES.get("ahpos_lbl_profile") or "").strip()
    if active_profile_key and isinstance(printer_profiles.get(active_profile_key), dict):
        base_default_cfg = {**base_default_cfg, **printer_profiles[active_profile_key]}

    can_save_barcode_settings = bool(
        request.user.role in ("owner", "admin", "manager")
        or request.user.has_module_perm("barcode_templates")
        or request.user.has_module_perm("settings")
    )

    return render(
        request,
        "catalog/labels.html",
        {
            "active_store": store,
            "store_cfg": store_cfg,
            "shop_cfg": shop_cfg,
            "categories": Category.objects.filter(shop=shop).order_by("name"),
            "brands": sorted(b for b in brands if b),
            "product_groups": sorted(g for g in groups if g),
            "products_json": json.dumps(products_data),
            "total_catalog_count": total_catalog_count,
            "has_explicit_filter": has_explicit_filter,
            "size_presets_json": json.dumps(SIZE_PRESETS),
            "preset_templates_json": json.dumps(PRESET_TEMPLATES),
            "saved_templates_json": json.dumps(saved_templates),
            "printer_profiles_json": json.dumps(printer_profiles),
            "active_profile_key": active_profile_key,
            "can_save_barcode_settings": can_save_barcode_settings,
            "default_config_json": json.dumps(base_default_cfg),
            "factory_config_json": json.dumps({
                k: v for k, v in _default_config(StoreSettings(store=store)).items()
            }),
            "preselect_product_id": preselect_product_id,
            "entitlements": shop_entitlements(shop),
            "user_perms": request.user.effective_permissions(),
        },
    )


@login_required
def label_search_products(request):
    """Lightweight server-side search & recommendation lookup (capped at 25 rows)."""
    require_module(request, "barcode_view")
    shop = request.shop
    store = getattr(request, "active_store", None) or Store.for_shop(shop)
    q = (request.GET.get("q") or "").strip()
    cat = (request.GET.get("category") or "").strip()
    grp = (request.GET.get("group") or "").strip()
    brand = (request.GET.get("brand") or "").strip()
    stock = (request.GET.get("stock") or "all").strip()
    rec = (request.GET.get("rec") or "").strip()

    qs = (
        Product.objects.filter(shop=shop)
        .alive()
        .for_store(store)
        .with_stock(store=store)
        .select_related("category")
    )
    if q:
        qs = qs.filter(Q(name__icontains=q) | Q(sku__icontains=q) | Q(barcode__icontains=q))
    if cat.isdigit():
        qs = qs.filter(category_id=int(cat))
    if grp:
        qs = qs.filter(product_group=grp)
    if brand:
        qs = qs.filter(brand__iexact=brand)

    if rec == "recommended" or (not q and not cat and not grp and not brand and stock == "all" and not rec):
        rows = list(_recommended_products_qs(shop, store))
    else:
        mode = rec or stock
        if mode in ("in", "in_stock"):
            qs = qs.filter(stock__gt=0)
        elif mode in ("low", "low_stock"):
            qs = qs.filter(stock__gt=0, stock__lte=F("reorder_level"))
        elif mode == "out":
            qs = qs.filter(stock__lte=0)
        elif mode == "no_barcode":
            qs = qs.filter(Q(barcode="") | Q(barcode__isnull=True))
        elif mode == "recent":
            qs = qs.filter(created_at__gte=timezone.now() - timedelta(days=7))
        rows = list(qs.order_by("name")[:25])

    return JsonResponse({"products": [_serialize_product(p, 0) for p in rows], "count": len(rows)})


@login_required
def label_barcode_svg(request):
    require_module(request, "barcode_view")
    code = request.GET.get("code", "").strip()
    btype = request.GET.get("type", "code128")
    show_num = request.GET.get("show_num", "1") != "0"

    def _f(name, default):
        raw = request.GET.get(name)
        if raw in (None, ""):
            return default
        try:
            return float(raw)
        except ValueError:
            return default

    width_mm = _f("width_mm", 50.0)
    height_mm = _f("height_mm", 30.0)
    dpi = int(_f("dpi", 203))
    bc_width_mm = _f("bc_width_mm", None)
    if bc_width_mm is not None and bc_width_mm <= 0:
        bc_width_mm = None
    bc_height_mm = _f("bc_height_mm", 9.0)
    scale_pct = _f("scale_pct", 100.0)
    quiet_left_mm = _f("quiet_left_mm", None)
    quiet_right_mm = _f("quiet_right_mm", None)

    ok, err = validate_barcode(code, btype)
    metrics = (
        barcode_layout_metrics(
            code,
            btype,
            label_width_mm=width_mm,
            label_height_mm=height_mm,
            dpi=dpi,
            barcode_width_mm=bc_width_mm,
            barcode_height_mm=bc_height_mm,
            scale_pct=scale_pct,
            quiet_left_mm=quiet_left_mm,
            quiet_right_mm=quiet_right_mm,
        )
        if code
        else {}
    )
    png_data_url = (
        render_barcode_png_data_url(
            code,
            btype,
            module_dots=metrics.get("module_dots") or 2,
            quiet_modules=metrics.get("quiet_modules") or (2 if btype == "qr" else 10),
            left_quiet_dots=metrics.get("left_quiet_dots"),
            right_quiet_dots=metrics.get("right_quiet_dots"),
            bar_height_dots=metrics.get("bar_height_dots") or 72,
        )
        if code and metrics.get("module_dots")
        else ""
    )
    svg = render_barcode_svg(code, btype, show_number=show_num, height=44, bar_width=2) if code else ""
    bars_svg = render_barcode_svg(code, btype, show_number=False, height=44, bar_width=metrics.get("module_dots") or 3, stretch_1d=False) if code else ""
    return JsonResponse({
        "svg": svg,
        "bars_svg": bars_svg,
        "png_data_url": png_data_url,
        "metrics": metrics,
        "valid": ok,
        "error": err,
    })


@login_required
@require_POST
def label_save_settings(request):
    """Persist shop/store & workstation-printer barcode dimension settings with backend validation."""
    if not (
        request.user.role in ("owner", "admin", "manager")
        or request.user.has_module_perm("barcode_templates")
        or request.user.has_module_perm("settings")
    ):
        return JsonResponse({"error": "Only administrators or managers can save barcode dimension settings."}, status=403)

    shop = request.shop
    store = getattr(request, "active_store", None) or Store.for_shop(shop)
    store_cfg = StoreSettings.for_store(store)
    payload = json.loads(request.body)
    printer_key = (payload.get("printer_key") or "").strip()[:120]
    reset_mode = bool(payload.get("reset", False))

    if reset_mode:
        fresh_default = _default_config(StoreSettings(store=store))
        existing_profiles = {}
        if isinstance(store_cfg.label_config, dict) and isinstance(store_cfg.label_config.get("printer_profiles"), dict):
            existing_profiles = dict(store_cfg.label_config["printer_profiles"])
            if printer_key:
                existing_profiles.pop(printer_key, None)
        cleaned = dict(fresh_default)
        store_cfg.label_config = {**cleaned, "printer_profiles": existing_profiles}
        store_cfg.default_label_size = "50x30"
        store_cfg.save(update_fields=["label_config", "default_label_size"])
        resp = JsonResponse({
            "message": "Barcode & label settings reset to defaults.",
            "config": cleaned,
            "printer_profiles": existing_profiles,
        })
        resp.delete_cookie("ahpos_lbl_profile")
        return resp

    raw_cfg = payload.get("config") or {}
    try:
        cleaned, err = _clean_barcode_config(raw_cfg, _default_config(store_cfg))
    except ValueError as e:
        return JsonResponse({"error": str(e)}, status=400)
    if err:
        return JsonResponse({"error": err}, status=400)

    sample_code = (payload.get("sample_code") or "").strip()
    if not sample_code:
        sample_code = "RK001" if cleaned["barcode_type"] in ("code128", "qr") else "8901234567893"
    metrics = barcode_layout_metrics(
        sample_code,
        cleaned["barcode_type"],
        label_width_mm=cleaned["width_mm"],
        label_height_mm=cleaned["height_mm"],
        dpi=cleaned["printer_dpi"],
        barcode_width_mm=cleaned["barcode_width_mm"] or None,
        barcode_height_mm=cleaned["barcode_height_mm"],
        scale_pct=cleaned["barcode_scale_pct"],
        quiet_left_mm=cleaned["quiet_left_mm"],
        quiet_right_mm=cleaned["quiet_right_mm"],
    )
    if not metrics.get("fit_ok"):
        return JsonResponse({"error": metrics.get("fit_warning") or "Invalid barcode dimensions for label size.", "metrics": metrics}, status=400)

    existing_profiles = {}
    if isinstance(store_cfg.label_config, dict) and isinstance(store_cfg.label_config.get("printer_profiles"), dict):
        existing_profiles = dict(store_cfg.label_config["printer_profiles"])
    if printer_key:
        existing_profiles[printer_key] = cleaned

    valid_sizes = {c[0] for c in StoreSettings._meta.get_field("default_label_size").choices}
    preset = cleaned.get("size_preset", store_cfg.default_label_size)
    store_cfg.default_label_size = preset if preset in valid_sizes else "custom"
    store_cfg.label_config = {**cleaned, "printer_profiles": existing_profiles}
    store_cfg.save(update_fields=["label_config", "default_label_size"])

    resp = JsonResponse({
        "message": f"Saved barcode settings{' for ' + printer_key if printer_key else ''}.",
        "config": cleaned,
        "metrics": metrics,
        "printer_profiles": existing_profiles,
    })
    if printer_key:
        resp.set_cookie("ahpos_lbl_profile", printer_key, max_age=86400 * 180, samesite="Lax")
    return resp


@login_required
@require_POST
def label_generate_barcodes(request):
    require_module(request, "barcode_generate")
    shop = request.shop
    payload = json.loads(request.body)
    product_ids = [int(pid) for pid in payload.get("product_ids", [])]
    btype = payload.get("barcode_type", "ean13")
    regenerate = bool(payload.get("regenerate", False))

    if not product_ids:
        return JsonResponse({"error": "No products selected."}, status=400)
    if len(product_ids) > 1:
        try:
            require_entitlement(shop, "barcode_bulk")
        except PlanLimitError as e:
            return JsonResponse({"error": str(e)}, status=403)
    if regenerate:
        require_module(request, "barcode_modify")

    products = Product.objects.filter(shop=shop, pk__in=product_ids).order_by("id")
    updated = []
    with transaction.atomic():
        for p in products:
            if p.barcode and not regenerate:
                continue
            p.barcode = generate_unique_barcode(shop, btype)
            p.save(update_fields=["barcode"])
            updated.append({
                "id": p.pk,
                "barcode": p.barcode,
                "svg": render_barcode_svg(p.barcode, btype, height=40, bar_width=2),
            })

    return JsonResponse({"message": f"Generated barcodes for {len(updated)} product(s).", "updated": updated})


@login_required
@require_POST
def label_update_barcode(request):
    require_module(request, "barcode_modify")
    shop = request.shop
    payload = json.loads(request.body)
    product = get_object_or_404(Product, pk=payload.get("product_id"), shop=shop)
    new_code = (payload.get("barcode") or "").strip()
    btype = payload.get("barcode_type", "code128")

    ok, err = validate_barcode(new_code, btype)
    if not ok:
        return JsonResponse({"error": err}, status=400)
    if Product.objects.filter(shop=shop, barcode=new_code).exclude(pk=product.pk).exists():
        return JsonResponse({"error": "Another product in your store already uses this barcode."}, status=400)

    product.barcode = new_code
    product.save(update_fields=["barcode"])
    return JsonResponse({
        "message": "Barcode updated.",
        "id": product.pk,
        "barcode": product.barcode,
    })


@login_required
@require_POST
def label_save_template(request):
    require_module(request, "barcode_templates")
    try:
        require_entitlement(request.shop, "barcode_templates")
    except PlanLimitError as e:
        return JsonResponse({"error": str(e)}, status=403)

    store = getattr(request, "active_store", None) or Store.for_shop(request.shop)
    payload = json.loads(request.body)
    name = (payload.get("name") or "").strip()
    config = payload.get("config") or {}
    if not name:
        return JsonResponse({"error": "Template name is required."}, status=400)

    tpl, _ = LabelTemplate.objects.update_or_create(
        shop=request.shop,
        store=store,
        name=name,
        defaults={"config": config},
    )
    if payload.get("set_store_default"):
        cfg = StoreSettings.for_store(store)
        valid_sizes = {c[0] for c in StoreSettings._meta.get_field("default_label_size").choices}
        preset = config.get("size_preset", cfg.default_label_size)
        cfg.default_label_size = preset if preset in valid_sizes else "custom"
        cfg.label_config = config
        cfg.save(update_fields=["default_label_size", "label_config"])

    return JsonResponse({
        "message": f"Template '{tpl.name}' saved.",
        "template": {"id": tpl.pk, "name": tpl.name, "config": tpl.config, "store_id": tpl.store_id},
    })


@login_required
@require_POST
def label_export_pdf(request):
    require_module(request, "barcode_pdf")
    try:
        require_entitlement(request.shop, "barcode_pdf")
    except PlanLimitError as e:
        return JsonResponse({"error": str(e)}, status=403)

    shop = request.shop
    store = getattr(request, "active_store", None) or Store.for_shop(shop)
    store_cfg = getattr(request, "store_settings", None) or StoreSettings.for_store(store)
    shop_cfg = getattr(request, "shop_settings", None) or ShopSettings.for_shop(shop)

    payload = json.loads(request.body)
    entries = payload.get("items") or []
    cfg = payload.get("config") or _default_config(store_cfg)

    if len(entries) > 1:
        try:
            require_entitlement(shop, "barcode_bulk")
        except PlanLimitError as e:
            return JsonResponse({"error": str(e)}, status=403)

    product_map = {
        p.pk: p
        for p in Product.objects.filter(shop=shop, pk__in=[int(e["id"]) for e in entries]).with_stock(store=store)
    }
    expanded: list[dict] = []
    for e in entries:
        p = product_map.get(int(e["id"]))
        if not p:
            continue
        qty = max(1, min(int(e.get("qty") or 1), 200))
        serialized = _serialize_product(p, qty)
        for _ in range(qty):
            expanded.append(serialized)
            if len(expanded) >= 500:
                break
        if len(expanded) >= 500:
            break

    if not expanded:
        return JsonResponse({"error": "Select at least one product to export."}, status=400)

    store_name = store_cfg.display_name or store.name or shop.name
    pdf_bytes = build_labels_pdf(expanded, cfg, store_name, shop_cfg.currency_symbol or "₹")
    resp = HttpResponse(pdf_bytes, content_type="application/pdf")
    resp["Content-Disposition"] = 'attachment; filename="ahpos-barcode-labels.pdf"'
    return resp
