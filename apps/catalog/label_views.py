from datetime import timedelta
from decimal import Decimal
import json

from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import Q
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from apps.purchases.models import Purchase
from apps.settings_app.entitlements import require_entitlement, shop_entitlements
from apps.settings_app.models import ShopSettings, StoreSettings
from apps.settings_app.permissions import PlanLimitError, require_module
from apps.tenants.models import Store
from .barcode import generate_unique_barcode, render_barcode_svg, validate_barcode
from .models import Brand, Category, LabelTemplate, Product
from .pdf_labels import build_labels_pdf

SIZE_PRESETS = {
    "25x15": {"label": "25mm × 15mm", "width_mm": 25, "height_mm": 15, "cols": 6, "rows": 14},
    "38x25": {"label": "38mm × 25mm", "width_mm": 38, "height_mm": 25, "cols": 4, "rows": 10},
    "50x25": {"label": "50mm × 25mm", "width_mm": 50, "height_mm": 25, "cols": 3, "rows": 10},
    "50x30": {"label": "50mm × 30mm", "width_mm": 50, "height_mm": 30, "cols": 3, "rows": 8},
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
        "orientation": "landscape",
        "paper_type": "a4",
        "font_size": "md",
        **{k: v for k, v in PRESET_TEMPLATES["price_tag"].items() if k != "name"},
    }
    if isinstance(store_cfg.label_config, dict):
        base.update(store_cfg.label_config)
    return base


def _serialize_product(p: Product, default_qty: int = 0) -> dict:
    disc_pct = ""
    disc_amt = ""
    if p.mrp and p.mrp > p.sell_price:
        saved = (p.mrp - p.sell_price).quantize(Decimal("0.01"))
        pct = ((saved / p.mrp) * Decimal("100")).quantize(Decimal("1"))
        disc_amt = f"{saved:.2f}"
        disc_pct = str(pct)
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
        "selected": default_qty > 0,
        "qty": default_qty or 1,
    }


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
    recent_only = request.GET.get("recent") == "1"
    preselect_product_id = None

    if purchase_id:
        purchase = get_object_or_404(Purchase.objects.prefetch_related("items"), pk=purchase_id, shop=shop)
        for item in purchase.items.all():
            pre_qty[item.product_id] = pre_qty.get(item.product_id, 0) + max(1, int(item.qty))

    products_qs = Product.objects.filter(shop=shop).for_store(store).with_stock(store=store).select_related("category").order_by("name")
    products_data = []
    brands = set(Brand.objects.filter(shop=shop).values_list("name", flat=True))
    groups = set()
    for p in products_qs:
        if p.brand:
            brands.add(p.brand)
        if p.product_group:
            groups.add(p.product_group)
        qty = pre_qty.get(p.pk, 0)
        if product_id and str(p.pk) == str(product_id):
            qty = max(qty, 1)
            preselect_product_id = p.pk
        elif category_id and str(p.category_id or "") == str(category_id):
            qty = max(qty, 1)
        elif recent_only and p.created_at >= timezone.now() - timedelta(days=7):
            qty = max(qty, 1)
        products_data.append(_serialize_product(p, qty))

    saved_templates = list(
        LabelTemplate.objects.filter(shop=shop)
        .filter(Q(store=store) | Q(store__isnull=True))
        .values("id", "name", "config", "store_id")
    )

    return render(
        request,
        "catalog/labels.html",
        {
            "active_store": store,
            "store_cfg": store_cfg,
            "shop_cfg": shop_cfg,
            "categories": Category.objects.filter(shop=shop).order_by("name"),
            "brands": sorted(brands),
            "product_groups": sorted(groups),
            "products_json": json.dumps(products_data),
            "size_presets_json": json.dumps(SIZE_PRESETS),
            "preset_templates_json": json.dumps(PRESET_TEMPLATES),
            "saved_templates_json": json.dumps(saved_templates),
            "default_config_json": json.dumps(_default_config(store_cfg)),
            "preselect_product_id": preselect_product_id,
            "entitlements": shop_entitlements(shop),
            "user_perms": request.user.effective_permissions(),
        },
    )


@login_required
def label_barcode_svg(request):
    require_module(request, "barcode_view")
    code = request.GET.get("code", "").strip()
    btype = request.GET.get("type", "code128")
    show_num = request.GET.get("show_num", "1") != "0"
    ok, err = validate_barcode(code, btype)
    svg = render_barcode_svg(code, btype, show_number=show_num, height=44, bar_width=2) if code else ""
    return JsonResponse({"svg": svg, "valid": ok, "error": err})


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
        cfg.default_label_size = config.get("size_preset", cfg.default_label_size)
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
