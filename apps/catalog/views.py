from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Count, F, Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from apps.settings_app.permissions import PlanLimitError, check_plan_limit, require_module
from apps.tenants.models import Store
from .barcode import generate_unique_barcode, render_barcode_svg
from .forms import BrandForm, CategoryForm, ProductForm, StockForm
from .models import Brand, Category, Product, StockMovement


def require_shop(request, manage=False, module="products"):
    require_module(request, module)
    if manage and request.user.role == "cashier":
        raise PermissionDenied


@login_required
def product_list(request):
    require_shop(request)
    q = request.GET.get("q", "").strip()
    tab = request.GET.get("tab", "all")
    default_view = request.store_settings.default_product_view if getattr(request, "store_settings", None) else "list"
    view_mode = request.GET.get("view") or default_view
    if view_mode not in ("list", "grid"):
        view_mode = "list"

    store = getattr(request, "active_store", None) or Store.for_shop(request.shop)
    products = (Product.objects.filter(shop=request.shop).for_store(store).with_stock(store=store)
                .select_related("category").order_by("name"))
    if q:
        products = products.filter(Q(name__icontains=q) | Q(sku__icontains=q) | Q(barcode=q))
    if tab == "low":
        products = products.filter(stock__gt=0, stock__lte=F("reorder_level"))
    elif tab == "out":
        products = products.filter(stock__lte=0)
    partial = request.headers.get("HX-Request")
    template = "catalog/_cards.html" if partial else "catalog/product_list.html"
    return render(
        request,
        template,
        {
            "products": products,
            "q": q,
            "tab": tab,
            "view_mode": view_mode,
            "can_manage": request.user.role != "cashier",
            "categories": Category.objects.filter(shop=request.shop).order_by("name"),
            "brands": Brand.objects.filter(shop=request.shop).order_by("name"),
            "batch_error": request.GET.get("batch_error", ""),
            "batch_msg": request.GET.get("batch_msg", ""),
        },
    )


@login_required
@require_POST
def product_batch_action(request):
    require_shop(request, manage=True)
    raw_ids = request.POST.getlist("product_ids")
    ids = [int(i) for i in raw_ids if str(i).isdigit()]
    action = request.POST.get("batch_action", "")
    if not ids:
        return redirect(f"{request.META.get('HTTP_REFERER') or '/products/'}?batch_error=Select+at+least+one+product.")

    qs = Product.objects.filter(shop=request.shop, pk__in=ids)
    updated = 0
    if action == "set_category":
        cat_id = request.POST.get("category_id") or ""
        cat = get_object_or_404(Category, pk=cat_id, shop=request.shop) if cat_id else None
        updated = qs.update(category=cat)
    elif action == "set_brand":
        brand = (request.POST.get("brand_name") or "").strip()
        updated = qs.update(brand=brand)
    elif action == "adjust_price":
        mode = request.POST.get("price_mode", "fixed")
        try:
            val = Decimal(str(request.POST.get("price_value") or "0"))
        except InvalidOperation:
            return redirect("/products/?batch_error=Enter+a+valid+price+number.")
        if val < 0:
            return redirect("/products/?batch_error=Price+value+cannot+be+negative.")
        with transaction.atomic():
            for p in qs.select_for_update():
                if mode == "pct_up":
                    new_p = (p.sell_price * (Decimal("100") + val) / Decimal("100")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                elif mode == "pct_down":
                    new_p = max(Decimal("0.00"), (p.sell_price * (Decimal("100") - val) / Decimal("100")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
                else:
                    new_p = val.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                if p.mrp is not None and new_p > p.mrp:
                    new_p = p.mrp
                p.sell_price = new_p
                p.save(update_fields=["sell_price"])
                updated += 1
    else:
        return redirect("/products/?batch_error=Unknown+batch+action.")

    return redirect(f"/products/?batch_msg=Updated+{updated}+product(s).")


def show_form(request, form, title):
    return render(request, "catalog/form.html", {"form": form, "title": title})


@login_required
def product_edit(request, pk=None):
    require_shop(request, manage=True)
    if pk:
        product = get_object_or_404(Product, pk=pk, shop=request.shop)
    else:
        threshold = request.store_settings.low_stock_threshold if getattr(request, "store_settings", None) else 5
        active_store = getattr(request, "active_store", None) or Store.for_shop(request.shop)
        product = Product(shop=request.shop, store=active_store, reorder_level=threshold)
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
                store = getattr(request, "active_store", None) or Store.for_shop(request.shop)
                StockMovement.objects.create(shop=request.shop, store=store, product=product,
                                             qty=opening, kind="opening")
        return redirect("products")
    return show_form(request, form, "Edit product" if pk else "Add product")


@login_required
def category_add(request):
    require_shop(request, manage=True)
    form = CategoryForm(request.POST or None)
    if form.is_valid():
        form.instance.shop = request.shop
        form.save()
        return redirect("products")
    return show_form(request, form, "Add category")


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
            Product.objects.filter(shop=request.shop)
            .for_store(store)
            .exclude(brand="")
            .values("brand")
            .annotate(total=Count("id"))
        )
    }
    brands = []
    for b in Brand.objects.filter(shop=request.shop):
        brands.append({
            "id": b.pk,
            "name": b.name,
            "count": counts.get(b.name.strip().lower(), 0),
        })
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
        StockMovement.objects.create(shop=request.shop, store=store, product=product,
                                     kind="adjustment", **form.cleaned_data)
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