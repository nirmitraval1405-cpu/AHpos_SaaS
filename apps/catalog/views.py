import csv
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from io import StringIO
import json

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, F, Q
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from apps.parties.models import Supplier
from apps.settings_app.entitlements import has_entitlement, require_entitlement, shop_entitlements
from apps.settings_app.permissions import PlanLimitError, check_plan_limit, require_module
from apps.tenants.models import Store
from .barcode import generate_unique_barcode, render_barcode_svg
from .exports import (
    DEFAULT_EXPORT_COLUMNS,
    EXPORT_COLUMNS,
    build_products_csv,
    build_products_pdf,
    build_products_xlsx,
    resolve_export_columns,
)
from .forms import BrandForm, CategoryForm, ProductForm, StockForm
from .imports import (
    TARGET_FIELDS,
    auto_map_columns,
    build_sample_csv,
    build_sample_xlsx,
    execute_import,
    parse_tabular_upload,
    validate_and_preview_import,
)
from .models import Brand, Category, Product, ProductAuditLog, StockMovement
from .services import (
    CatalogError,
    build_category_tree,
    build_inventory_valuation,
    build_maintenance_diagnostics,
    delete_category,
    duplicate_product,
    find_duplicate_products,
    flatten_category_tree,
    log_product_activity,
    merge_products,
    preview_or_apply_bulk,
    reorder_categories,
    restore_products,
    save_category,
    soft_delete_products,
    toggle_product_active,
)


def require_shop(request, manage=False, module="products"):
    require_module(request, module)
    if manage and request.user.role == "cashier":
        raise PermissionDenied


def _filtered_products_queryset(request, shop, store):
    """Build filtered, sorted Product queryset with stock annotation and filter summary."""
    tab = (request.GET.get("tab") or "all").strip()
    q = (request.GET.get("q") or "").strip()
    category_id = (request.GET.get("category") or "").strip()
    brand = (request.GET.get("brand") or "").strip()
    supplier_id = (request.GET.get("supplier") or "").strip()
    product_type = (request.GET.get("ptype") or "").strip()
    stock_filter = (request.GET.get("stock_status") or "").strip()
    active_filter = (request.GET.get("active_status") or "").strip()
    gst_filter = (request.GET.get("gst") or "").strip()
    min_price = (request.GET.get("min_price") or "").strip()
    max_price = (request.GET.get("max_price") or "").strip()
    sort = (request.GET.get("sort") or "name").strip()

    if tab == "trash":
        qs = Product.objects.filter(shop=shop).deleted_only()
    else:
        qs = Product.objects.filter(shop=shop).alive()

    qs = qs.for_store(store).with_stock(store=store).select_related("category", "supplier")

    summary_parts = []
    if tab == "low":
        qs = qs.filter(stock__gt=0, stock__lte=F("reorder_level"))
        summary_parts.append("Low stock")
    elif tab == "out":
        qs = qs.filter(stock__lte=0)
        summary_parts.append("Out of stock")
    elif tab == "inactive":
        qs = qs.filter(is_active=False)
        summary_parts.append("Inactive")
    elif tab == "trash":
        summary_parts.append("Trash")

    if q:
        qs = qs.filter(
            Q(name__icontains=q) | Q(sku__icontains=q) | Q(barcode__icontains=q) | Q(hsn_code__icontains=q)
        )
        summary_parts.append(f"Search='{q}'")

    if category_id == "none":
        qs = qs.filter(category__isnull=True)
        summary_parts.append("Uncategorized")
    elif category_id.isdigit():
        cat = Category.objects.filter(shop=shop, pk=int(category_id)).first()
        if cat:
            qs = qs.filter(category_id__in=cat.descendant_ids())
            summary_parts.append(f"Group={cat.name}")

    if brand:
        qs = qs.filter(brand__iexact=brand)
        summary_parts.append(f"Brand={brand}")

    if gst_filter:
        try:
            g_dec = Decimal(gst_filter)
            qs = qs.filter(gst_rate=g_dec)
            summary_parts.append(f"GST={g_dec}%")
        except InvalidOperation:
            pass

    if has_entitlement(shop, "advanced_filters"):
        if supplier_id.isdigit():
            qs = qs.filter(supplier_id=int(supplier_id))
            summary_parts.append("Supplier filter")
        if product_type in dict(Product.ProductType.choices):
            qs = qs.filter(product_type=product_type)
            summary_parts.append(f"Type={product_type}")
        if stock_filter == "in":
            qs = qs.filter(stock__gt=F("reorder_level"))
        elif stock_filter == "low":
            qs = qs.filter(stock__gt=0, stock__lte=F("reorder_level"))
        elif stock_filter == "out":
            qs = qs.filter(stock__lte=0)
        if active_filter == "active":
            qs = qs.filter(is_active=True)
        elif active_filter == "inactive":
            qs = qs.filter(is_active=False)
        try:
            if min_price:
                qs = qs.filter(sell_price__gte=Decimal(min_price))
            if max_price:
                qs = qs.filter(sell_price__lte=Decimal(max_price))
        except InvalidOperation:
            pass

    sort_map = {
        "name": ("name", "id"),
        "-name": ("-name", "-id"),
        "sell_price": ("sell_price", "name"),
        "-sell_price": ("-sell_price", "name"),
        "stock": ("stock", "name"),
        "-stock": ("-stock", "name"),
        "-created_at": ("-created_at", "-id"),
        "created_at": ("created_at", "id"),
    }
    qs = qs.order_by(*sort_map.get(sort, ("name", "id")))

    filters = {
        "tab": tab,
        "q": q,
        "category": category_id,
        "brand": brand,
        "supplier": supplier_id,
        "ptype": product_type,
        "stock_status": stock_filter,
        "active_status": active_filter,
        "gst": gst_filter,
        "min_price": min_price,
        "max_price": max_price,
        "sort": sort,
    }
    return qs, filters, ", ".join(summary_parts) or "All products"


@login_required
def product_list(request):
    require_shop(request)
    shop = request.shop
    store = getattr(request, "active_store", None) or Store.for_shop(shop)
    default_view = request.store_settings.default_product_view if getattr(request, "store_settings", None) else "list"
    view_mode = request.GET.get("view") or default_view
    if view_mode not in ("list", "grid"):
        view_mode = "list"

    qs, filters, _ = _filtered_products_queryset(request, shop, store)
    try:
        per_page = int(request.GET.get("per_page") or 25)
    except ValueError:
        per_page = 25
    if per_page not in (25, 50, 100, 200):
        per_page = 25

    paginator = Paginator(qs, per_page)
    page_obj = paginator.get_page(request.GET.get("page"))

    show_hidden_cats = request.GET.get("show_hidden") == "1"
    cat_q = (request.GET.get("cat_q") or "").strip()
    cat_tree = build_category_tree(shop, include_hidden=show_hidden_cats, store=store, q=cat_q)
    flat_cats = flatten_category_tree(cat_tree)

    alive_base = Product.objects.filter(shop=shop, is_deleted=False).for_store(store)
    total_products_count = alive_base.count()
    trash_count = Product.objects.filter(shop=shop, is_deleted=True).count()
    entitlements = shop_entitlements(shop)
    perms = request.user.effective_permissions()

    partial = request.headers.get("HX-Request") and not request.headers.get("HX-Boosted")
    template = "catalog/_cards.html" if partial else "catalog/product_list.html"

    ctx = {
        "products": page_obj,
        "page_obj": page_obj,
        "per_page": per_page,
        "filtered_count": paginator.count,
        "total_products_count": total_products_count,
        "trash_count": trash_count,
        "q": filters["q"],
        "tab": filters["tab"],
        "filters": filters,
        "view_mode": view_mode,
        "can_manage": request.user.role != "cashier",
        "categories": Category.objects.filter(shop=shop).order_by("sort_order", "name"),
        "cat_tree_json": json.dumps(cat_tree),
        "flat_cats": flat_cats,
        "show_hidden_cats": show_hidden_cats,
        "cat_q": cat_q,
        "brands": Brand.objects.filter(shop=shop).order_by("name"),
        "suppliers": Supplier.objects.filter(shop=shop, is_active=True).order_by("name"),
        "product_types": Product.ProductType.choices,
        "gst_rates_list": ["0", "5", "12", "18", "28"],
        "export_columns": EXPORT_COLUMNS,
        "default_export_cols": DEFAULT_EXPORT_COLUMNS,
        "entitlements": entitlements,
        "user_perms": perms,
        "batch_error": request.GET.get("batch_error", ""),
        "batch_msg": request.GET.get("batch_msg", ""),
    }
    return render(request, template, ctx)


@login_required
def product_detail(request, pk):
    require_shop(request)
    shop = request.shop
    store = getattr(request, "active_store", None) or Store.for_shop(shop)
    product = get_object_or_404(
        Product.objects.select_related("category", "supplier", "deleted_by", "merged_into"),
        pk=pk,
        shop=shop,
    )
    branch_stocks = []
    for st in Store.objects.filter(shop=shop, is_active=True).order_by("-is_main", "id"):
        branch_stocks.append({"store": st, "stock": product.stock_for_store(st)})
    movements = StockMovement.objects.filter(shop=shop, product=product).select_related("store").order_by("-created_at", "-id")[:25]
    logs = ProductAuditLog.objects.filter(shop=shop, product=product).select_related("actor")[:25]
    btype = request.store_settings.default_barcode_type if getattr(request, "store_settings", None) else "ean13"
    barcode_svg = render_barcode_svg(product.barcode, btype, height=46, bar_width=2) if product.barcode else ""
    margin_amt = (product.sell_price - product.cost_price).quantize(Decimal("0.01"))
    margin_pct = ((margin_amt / product.sell_price) * Decimal("100")).quantize(Decimal("0.01")) if product.sell_price > 0 else Decimal("0.00")

    return render(
        request,
        "catalog/detail.html",
        {
            "product": product,
            "active_store": store,
            "current_stock": product.stock_for_store(store),
            "branch_stocks": branch_stocks,
            "movements": movements,
            "logs": logs,
            "barcode_svg": barcode_svg,
            "margin_amt": margin_amt,
            "margin_pct": margin_pct,
            "can_manage": request.user.role != "cashier",
            "entitlements": shop_entitlements(shop),
            "user_perms": request.user.effective_permissions(),
        },
    )


@login_required
@require_POST
def product_batch_action(request):
    require_shop(request, manage=True)
    shop = request.shop
    store = getattr(request, "active_store", None) or Store.for_shop(shop)
    action = (request.POST.get("batch_action") or "").strip()
    raw_ids = request.POST.getlist("product_ids")
    ids = [int(i) for i in raw_ids if str(i).isdigit()]
    is_preview = request.POST.get("preview") == "1"
    wants_json = is_preview or request.headers.get("X-Requested-With") == "XMLHttpRequest" or "application/json" in (request.META.get("HTTP_ACCEPT") or "")

    # Permission & plan entitlement checks per action
    if action in ("soft_delete", "restore"):
        require_module(request, "product_delete")
    elif action == "purge":
        require_module(request, "product_purge")
        try:
            require_entitlement(shop, "product_purge")
        except PlanLimitError as e:
            if wants_json:
                return JsonResponse({"error": str(e)}, status=403)
            return redirect(f"{reverse('products')}?batch_error={str(e)}")
    elif action in ("set_discount", "adjust_stock"):
        try:
            require_entitlement(shop, "product_bulk_ops")
        except PlanLimitError as e:
            if wants_json:
                return JsonResponse({"error": str(e)}, status=403)
            return redirect(f"{reverse('products')}?batch_error={str(e)}")

    try:
        result = preview_or_apply_bulk(
            shop,
            product_ids=ids,
            action=action,
            params=request.POST,
            actor=request.user,
            store=store,
            preview_only=is_preview,
        )
        if wants_json:
            return JsonResponse(result)
        return redirect(f"{reverse('products')}?batch_msg={result.get('message', 'Updated.')}")
    except CatalogError as e:
        if wants_json:
            return JsonResponse({"error": str(e)}, status=400)
        return redirect(f"{reverse('products')}?batch_error={str(e)}")


def show_form(request, form, title, extra=None):
    ctx = {"form": form, "title": title}
    if extra:
        ctx.update(extra)
    return render(request, "catalog/form.html", ctx)


@login_required
def product_edit(request, pk=None):
    require_shop(request, manage=True)
    active_store = getattr(request, "active_store", None) or Store.for_shop(request.shop)
    if pk:
        product = get_object_or_404(Product, pk=pk, shop=request.shop)
        old_snap = {
            "name": product.name, "sku": product.sku,
            "sell_price": str(product.sell_price), "gst_rate": str(product.gst_rate),
            "is_active": product.is_active,
        }
    else:
        threshold = request.store_settings.low_stock_threshold if getattr(request, "store_settings", None) else 5
        product = Product(shop=request.shop, store=active_store, reorder_level=threshold)
        old_snap = {}

    form = ProductForm(request.POST or None, request.FILES or None, instance=product, shop=request.shop)
    if form.is_valid():
        if not pk:
            try:
                check_plan_limit(request.shop, "products")
            except PlanLimitError as e:
                form.add_error(None, str(e))
                return show_form(request, form, "Add product")
        with transaction.atomic():
            product = form.save()
            opening = form.cleaned_data.get("opening_stock")
            if opening:
                StockMovement.objects.create(
                    shop=request.shop, store=active_store, product=product, qty=opening, kind="opening"
                )
            log_product_activity(
                request.shop,
                product=product,
                actor=request.user,
                store=active_store,
                action="product.update" if pk else "product.create",
                summary=f"{'Updated' if pk else 'Created'} product {product.name} ({product.sku})",
                details={"before": old_snap, "sell_price": str(product.sell_price), "gst_rate": str(product.gst_rate)} if pk else {},
            )
        return redirect("products")
    return show_form(request, form, "Edit product" if pk else "Add product")


@login_required
@require_POST
def product_duplicate(request, pk):
    require_shop(request, manage=True)
    store = getattr(request, "active_store", None) or Store.for_shop(request.shop)
    try:
        copy_obj = duplicate_product(request.shop, pk, request.user, store=store)
        messages.success(request, f"Duplicated as '{copy_obj.name}' ({copy_obj.sku}).")
        return redirect("product_edit", pk=copy_obj.pk)
    except (CatalogError, PlanLimitError) as e:
        messages.error(request, str(e))
        return redirect("products")


@login_required
@require_POST
def product_toggle_active_view(request, pk):
    require_shop(request, manage=True)
    store = getattr(request, "active_store", None) or Store.for_shop(request.shop)
    try:
        p = toggle_product_active(request.shop, pk, request.user, store=store)
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return JsonResponse({"id": p.pk, "is_active": p.is_active})
        messages.success(request, f"{p.name} marked {'Active' if p.is_active else 'Inactive'}.")
    except CatalogError as e:
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return JsonResponse({"error": str(e)}, status=400)
        messages.error(request, str(e))
    return redirect("products")


@login_required
@require_POST
def product_delete_view(request, pk):
    require_shop(request, manage=True, module="product_delete")
    store = getattr(request, "active_store", None) or Store.for_shop(request.shop)
    get_object_or_404(Product, pk=pk, shop=request.shop)
    cnt = soft_delete_products(request.shop, [pk], request.user, store=store)
    messages.success(request, f"Moved {cnt} product to Trash.")
    return redirect("products")


@login_required
@require_POST
def product_restore_view(request, pk):
    require_shop(request, manage=True, module="product_delete")
    store = getattr(request, "active_store", None) or Store.for_shop(request.shop)
    get_object_or_404(Product, pk=pk, shop=request.shop)
    res = restore_products(request.shop, [pk], request.user, store=store)
    if res["restored"]:
        messages.success(request, "Product restored from Trash.")
    else:
        messages.error(request, "; ".join(res["skipped"]) or "Could not restore product.")
    return redirect(f"{reverse('products')}?tab=trash")


@login_required
@require_POST
def product_merge_view(request):
    require_shop(request, manage=True, module="product_merge")
    try:
        require_entitlement(request.shop, "product_merge")
    except PlanLimitError as e:
        return JsonResponse({"error": str(e)}, status=403)

    store = getattr(request, "active_store", None) or Store.for_shop(request.shop)
    try:
        if request.content_type and "application/json" in request.content_type:
            payload = json.loads(request.body)
            target_id = int(payload.get("target_id") or 0)
            source_ids = [int(i) for i in payload.get("source_ids") or []]
        else:
            target_id = int(request.POST.get("target_id") or 0)
            source_ids = [int(i) for i in request.POST.getlist("source_ids") if str(i).isdigit()]
        res = merge_products(request.shop, source_ids=source_ids, target_id=target_id, actor=request.user, store=store)
        msg = f"Merged {res['merged_count']} product(s) into {res['target'].name} ({res['target'].sku})."
        if request.content_type and "application/json" in request.content_type:
            return JsonResponse({"message": msg, "target_id": res["target"].pk, "moved": res["moved"]})
        messages.success(request, msg)
    except (CatalogError, ValueError, TypeError) as e:
        if request.content_type and "application/json" in request.content_type:
            return JsonResponse({"error": str(e)}, status=400)
        messages.error(request, str(e))
    return redirect("products")


# --- Category / Group Management ---
@login_required
def category_add(request):
    require_shop(request, manage=True)
    form = CategoryForm(request.POST or None, shop=request.shop)
    if form.is_valid():
        try:
            save_category(
                request.shop,
                name=form.cleaned_data["name"],
                parent_id=form.cleaned_data["parent"].pk if form.cleaned_data.get("parent") else None,
                description=form.cleaned_data.get("description", ""),
                is_hidden=bool(form.cleaned_data.get("is_hidden")),
            )
            return redirect("products")
        except CatalogError as e:
            form.add_error(None, str(e))
    return show_form(request, form, "Add category")


@login_required
@require_POST
def category_save_view(request):
    require_shop(request, manage=True)
    cid = request.POST.get("id")
    cat = get_object_or_404(Category, pk=cid, shop=request.shop) if cid else None
    raw_pid = request.POST.get("parent_id")
    parent_id = int(raw_pid) if raw_pid and str(raw_pid).isdigit() else None
    try:
        saved = save_category(
            request.shop,
            category=cat,
            name=request.POST.get("name", ""),
            parent_id=parent_id,
            description=request.POST.get("description", ""),
            is_hidden=request.POST.get("is_hidden") in ("1", "true", "on"),
        )
        return JsonResponse({"message": f"Saved group '{saved.name}'.", "id": saved.pk, "name": saved.name})
    except CatalogError as e:
        return JsonResponse({"error": str(e)}, status=400)


@login_required
@require_POST
def category_delete_view(request, pk):
    require_shop(request, manage=True)
    move_to = request.POST.get("move_to_id")
    move_id = int(move_to) if move_to and str(move_to).isdigit() else None
    try:
        name = delete_category(request.shop, pk, move_to_id=move_id)
        return JsonResponse({"message": f"Deleted group '{name}'."})
    except CatalogError as e:
        return JsonResponse({"error": str(e)}, status=400)


@login_required
@require_POST
def category_toggle_hidden(request, pk):
    require_shop(request, manage=True)
    cat = get_object_or_404(Category, pk=pk, shop=request.shop)
    cat.is_hidden = not cat.is_hidden
    cat.save(update_fields=["is_hidden"])
    return JsonResponse({"id": cat.pk, "is_hidden": cat.is_hidden})


@login_required
@require_POST
def category_reorder_view(request):
    require_shop(request, manage=True)
    try:
        payload = json.loads(request.body)
        updated = reorder_categories(request.shop, payload.get("items") or [])
        return JsonResponse({"message": f"Updated order for {updated} group(s)."})
    except (CatalogError, ValueError, TypeError, json.JSONDecodeError) as e:
        return JsonResponse({"error": str(e)}, status=400)


# --- Brands & Stock Adjustment & Barcodes ---
@login_required
def brand_list(request):
    require_shop(request)
    can_manage = request.user.role != "cashier"
    form = BrandForm(request.POST or None, shop=request.shop)
    if request.method == "POST":
        if not can_manage:
            raise PermissionDenied
        if form.is_valid():
            brand = form.save(commit=False)
            brand.shop = request.shop
            brand.save()
            return redirect("brands")

    store = getattr(request, "active_store", None) or Store.for_shop(request.shop)
    counts = {
        row["brand"].strip().lower(): row["total"]
        for row in (
            Product.objects.filter(shop=request.shop, is_deleted=False)
            .for_store(store)
            .exclude(brand="")
            .values("brand")
            .annotate(total=Count("id"))
        )
    }
    brands = [
        {"id": b.pk, "name": b.name, "count": counts.get(b.name.strip().lower(), 0)}
        for b in Brand.objects.filter(shop=request.shop)
    ]
    return render(request, "catalog/brands.html", {"brands": brands, "form": form, "can_manage": can_manage})


@login_required
@require_POST
def brand_delete(request, pk):
    require_shop(request, manage=True)
    brand = get_object_or_404(Brand, pk=pk, shop=request.shop)
    brand.delete()
    return redirect("brands")


@login_required
def stock_adjust(request, pk):
    require_shop(request, manage=True, module="inventory")
    product = get_object_or_404(Product, pk=pk, shop=request.shop)
    form = StockForm(request.POST or None)
    if form.is_valid():
        store = getattr(request, "active_store", None) or Store.for_shop(request.shop)
        StockMovement.objects.create(
            shop=request.shop, store=store, product=product, kind="adjustment", **form.cleaned_data
        )
        log_product_activity(
            request.shop,
            product=product,
            actor=request.user,
            store=store,
            action="stock.adjust",
            summary=f"Adjusted stock by {form.cleaned_data['qty']:+g} in {store.name}",
            details={"note": form.cleaned_data.get("note", "")},
        )
        return redirect("products")
    return show_form(request, form, f"Adjust stock: {product.name}")


@login_required
def barcode_generate(request):
    require_shop(request, manage=True)
    btype = request.store_settings.default_barcode_type if getattr(request, "store_settings", None) else "ean13"
    return JsonResponse({"barcode": generate_unique_barcode(request.shop, btype)})


@login_required
def product_barcode(request, pk):
    require_shop(request)
    product = get_object_or_404(Product, pk=pk, shop=request.shop)
    if request.method == "POST":
        require_shop(request, manage=True)
        btype = request.store_settings.default_barcode_type if getattr(request, "store_settings", None) else "ean13"
        product.barcode = generate_unique_barcode(request.shop, btype)
        product.save(update_fields=["barcode"])
        log_product_activity(
            request.shop, product=product, actor=request.user,
            action="product.barcode", summary=f"Generated {btype.upper()} barcode {product.barcode}",
        )
        if request.GET.get("next") == "products":
            return redirect("products")
        return redirect("product_barcode", pk=product.pk)

    try:
        copies = max(1, min(int(request.GET.get("copies", 1) or 1), 40))
    except ValueError:
        copies = 1
    btype = request.store_settings.default_barcode_type if getattr(request, "store_settings", None) else "ean13"
    svg = render_barcode_svg(product.barcode, btype) if product.barcode else ""
    return render(
        request,
        "catalog/barcode.html",
        {"product": product, "svg": svg, "copies": copies, "copy_range": range(copies)},
    )


# --- Printing & Export ---
def _resolve_scope_products(request, shop, store):
    scope = (request.GET.get("scope") or "filtered").strip()
    ids_raw = (request.GET.get("ids") or "").strip()
    if scope == "selected" and ids_raw:
        ids = [int(x) for x in ids_raw.split(",") if x.strip().isdigit()]
        qs = Product.objects.filter(shop=shop, is_deleted=False, pk__in=ids).with_stock(store=store).select_related("category", "supplier").order_by("name")
        return qs, f"{len(ids)} selected product(s)"
    if scope == "all":
        qs = Product.objects.filter(shop=shop, is_deleted=False).for_store(store).with_stock(store=store).select_related("category", "supplier").order_by("name")
        return qs, "All active products"
    qs, _, filter_summary = _filtered_products_queryset(request, shop, store)
    return qs, filter_summary


@login_required
def product_print(request):
    require_shop(request)
    shop = request.shop
    store = getattr(request, "active_store", None) or Store.for_shop(shop)
    store_cfg = getattr(request, "store_settings", None)
    qs, filter_summary = _resolve_scope_products(request, shop, store)
    cols = resolve_export_columns(request.GET.getlist("cols") or [c for c in (request.GET.get("cols") or "").split(",") if c])
    products = list(qs[:1000])
    rows = []
    from .exports import _cell_value
    for p in products:
        rows.append([_cell_value(p, c) for c in cols])
    col_headers = [dict(EXPORT_COLUMNS)[c] for c in cols]

    return render(
        request,
        "catalog/print.html",
        {
            "shop": shop,
            "store": store,
            "store_cfg": store_cfg,
            "filter_summary": filter_summary,
            "col_headers": col_headers,
            "rows": rows,
            "total_count": len(rows),
            "all_columns": EXPORT_COLUMNS,
            "selected_cols": cols,
            "scope": request.GET.get("scope", "filtered"),
        },
    )


@login_required
def product_export(request):
    require_shop(request, module="product_import_export")
    shop = request.shop
    store = getattr(request, "active_store", None) or Store.for_shop(shop)
    fmt = (request.GET.get("format") or "csv").strip().lower()
    raw_cols = request.GET.getlist("cols")
    if len(raw_cols) == 1 and "," in raw_cols[0]:
        raw_cols = [c.strip() for c in raw_cols[0].split(",") if c.strip()]
    cols = resolve_export_columns(raw_cols)

    if fmt == "xlsx":
        try:
            require_entitlement(shop, "advanced_import_export")
        except PlanLimitError as e:
            messages.error(request, str(e))
            return redirect("products")
    elif fmt == "pdf":
        try:
            require_entitlement(shop, "product_pdf_export")
        except PlanLimitError as e:
            messages.error(request, str(e))
            return redirect("products")

    qs, filter_summary = _resolve_scope_products(request, shop, store)
    products = list(qs)

    if fmt == "xlsx":
        data = build_products_xlsx(products, cols, sheet_title="Products")
        resp = HttpResponse(data, content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        resp["Content-Disposition"] = 'attachment; filename="ahpos-products.xlsx"'
        return resp
    if fmt == "pdf":
        data = build_products_pdf(products, cols, shop=shop, store=store, filter_summary=filter_summary)
        resp = HttpResponse(data, content_type="application/pdf")
        resp["Content-Disposition"] = 'attachment; filename="ahpos-products.pdf"'
        return resp

    data = build_products_csv(products, cols)
    resp = HttpResponse(data, content_type="text/csv; charset=utf-8")
    resp["Content-Disposition"] = 'attachment; filename="ahpos-products.csv"'
    return resp


# --- Import Wizard ---
@login_required
def product_import_sample(request):
    require_shop(request, module="product_import_export")
    fmt = (request.GET.get("format") or "csv").lower()
    if fmt == "xlsx":
        try:
            require_entitlement(request.shop, "advanced_import_export")
        except PlanLimitError as e:
            messages.error(request, str(e))
            return redirect("product_import")
        resp = HttpResponse(
            build_sample_xlsx(),
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        resp["Content-Disposition"] = 'attachment; filename="ahpos-products-sample.xlsx"'
        return resp
    resp = HttpResponse(build_sample_csv(), content_type="text/csv; charset=utf-8")
    resp["Content-Disposition"] = 'attachment; filename="ahpos-products-sample.csv"'
    return resp


@login_required
def product_import_view(request):
    require_shop(request, manage=True, module="product_import_export")
    shop = request.shop
    store = getattr(request, "active_store", None) or Store.for_shop(shop)
    btype = request.store_settings.default_barcode_type if getattr(request, "store_settings", None) else "code128"
    adv_import = has_entitlement(shop, "advanced_import_export")

    step = "upload"
    headers = []
    preview_data = None
    mapping = {}
    mode = "create" if not adv_import else "upsert"
    import_result = None
    error_msg = ""

    session_key = f"catalog_import_{shop.pk}"

    if request.method == "POST":
        stage = request.POST.get("stage", "upload")
        if stage == "upload":
            f = request.FILES.get("import_file")
            req_mode = request.POST.get("mode", "create")
            mode = req_mode if (adv_import or req_mode == "create") else "create"
            if f and f.name.lower().endswith(".xlsx") and not adv_import:
                error_msg = "Excel (.xlsx) import requires a Pro or Business plan."
            else:
                try:
                    headers, rows = parse_tabular_upload(f)
                    mapping = auto_map_columns(headers)
                    request.session[session_key] = {"headers": headers, "rows": rows[:1000], "mode": mode}
                    preview_data = validate_and_preview_import(
                        shop, headers, rows, mapping, mode=mode, barcode_type=btype, store=store
                    )
                    step = "preview"
                except CatalogError as e:
                    error_msg = str(e)
        elif stage == "remap":
            st = request.session.get(session_key)
            if not st:
                error_msg = "Import session expired. Please upload your file again."
            else:
                headers, rows = st["headers"], st["rows"]
                req_mode = request.POST.get("mode", st.get("mode", "create"))
                mode = req_mode if (adv_import or req_mode == "create") else "create"
                for fk, _ in TARGET_FIELDS:
                    raw_col = request.POST.get(f"map_{fk}", "")
                    mapping[fk] = int(raw_col) if raw_col.isdigit() else None
                st["mode"] = mode
                request.session[session_key] = st
                preview_data = validate_and_preview_import(
                    shop, headers, rows, mapping, mode=mode, barcode_type=btype, store=store
                )
                step = "preview"
        elif stage == "confirm":
            st = request.session.get(session_key)
            if not st:
                error_msg = "Import session expired. Please upload your file again."
            else:
                headers, rows = st["headers"], st["rows"]
                mode = st.get("mode", "create")
                for fk, _ in TARGET_FIELDS:
                    raw_col = request.POST.get(f"map_{fk}", "")
                    mapping[fk] = int(raw_col) if raw_col.isdigit() else None
                preview_data = validate_and_preview_import(
                    shop, headers, rows, mapping, mode=mode, barcode_type=btype, store=store
                )
                import_result = execute_import(shop, store, request.user, preview_data["rows"])
                request.session.pop(session_key, None)
                step = "done"

    return render(
        request,
        "catalog/import.html",
        {
            "step": step,
            "headers": headers,
            "mapping": mapping,
            "target_fields": TARGET_FIELDS,
            "preview_data": preview_data,
            "mode": mode,
            "adv_import": adv_import,
            "import_result": import_result,
            "error_msg": error_msg,
            "active_store": store,
            "entitlements": shop_entitlements(shop),
        },
    )


# --- Activity & Maintenance / Valuation ---
@login_required
def product_activity_view(request):
    require_shop(request, module="products")
    try:
        require_entitlement(request.shop, "product_activity")
    except PlanLimitError as e:
        messages.error(request, str(e))
        return redirect("products")

    q = (request.GET.get("q") or "").strip()
    act = (request.GET.get("action") or "").strip()
    qs = ProductAuditLog.objects.filter(shop=request.shop).select_related("product", "actor", "store")
    if q:
        qs = qs.filter(Q(product_name__icontains=q) | Q(product_sku__icontains=q) | Q(summary__icontains=q))
    if act:
        qs = qs.filter(action=act)
    page_obj = Paginator(qs, 30).get_page(request.GET.get("page"))
    actions = list(ProductAuditLog.objects.filter(shop=request.shop).values_list("action", flat=True).distinct().order_by("action"))
    return render(
        request,
        "catalog/activity.html",
        {"page_obj": page_obj, "q": q, "act": act, "actions": actions},
    )


@login_required
def product_maintenance_view(request):
    require_shop(request, manage=True)
    shop = request.shop
    store = getattr(request, "active_store", None) or Store.for_shop(shop)
    tab = (request.GET.get("tab") or "duplicates").strip()
    ents = shop_entitlements(shop)["features"]

    ctx = {
        "tab": tab,
        "active_store": store,
        "entitlements": shop_entitlements(shop),
        "user_perms": request.user.effective_permissions(),
        "dup_data": None,
        "diag_data": None,
        "val_data": None,
    }
    if tab == "duplicates":
        if ents.get("product_duplicate_finder"):
            ctx["dup_data"] = find_duplicate_products(shop, store=store)
    elif tab == "valuation":
        if ents.get("inventory_valuation"):
            ctx["val_data"] = build_inventory_valuation(shop, store=store)
    else:
        if ents.get("product_maintenance"):
            ctx["diag_data"] = build_maintenance_diagnostics(shop, store=store)

    return render(request, "catalog/maintenance.html", ctx)
