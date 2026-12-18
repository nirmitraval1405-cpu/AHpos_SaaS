import json
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Count, Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from apps.tenants.models import Store
from .models import Product, StockTransfer
from .transfers import TransferError, cancel_transfer, create_transfer_request, dispatch_transfer, receive_transfer
from .views import require_shop


@login_required
def transfer_list(request):
    require_shop(request, module="inventory")
    shop = request.shop
    active_store = getattr(request, "active_store", None) or Store.for_shop(shop)
    status_filter = (request.GET.get("status") or "").strip()
    direction = (request.GET.get("direction") or "all").strip()

    qs = (
        StockTransfer.objects.filter(shop=shop)
        .select_related("from_store", "to_store", "requested_by", "dispatched_by", "received_by")
        .annotate(item_count=Count("items"))
        .order_by("-created_at", "-id")
    )
    if status_filter in dict(StockTransfer.Status.choices):
        qs = qs.filter(status=status_filter)
    if direction == "out":
        qs = qs.filter(from_store=active_store)
    elif direction == "in":
        qs = qs.filter(to_store=active_store)

    all_transfers = StockTransfer.objects.filter(shop=shop)
    counts = {
        "requested": all_transfers.filter(status=StockTransfer.Status.REQUESTED).count(),
        "in_transit": all_transfers.filter(status=StockTransfer.Status.IN_TRANSIT).count(),
        "received": all_transfers.filter(status=StockTransfer.Status.RECEIVED).count(),
    }
    store_count = Store.objects.filter(shop=shop, is_active=True).count()
    return render(
        request,
        "catalog/transfers_list.html",
        {
            "transfers": qs[:100],
            "active_store": active_store,
            "status_filter": status_filter,
            "direction": direction,
            "counts": counts,
            "store_count": store_count,
            "can_manage": request.user.role != "cashier",
        },
    )


@login_required
def transfer_create(request):
    require_shop(request, module="inventory")
    shop = request.shop
    active_store = getattr(request, "active_store", None) or Store.for_shop(shop)
    stores = list(Store.objects.filter(shop=shop, is_active=True).order_by("-is_main", "id"))
    products = list(Product.objects.filter(shop=shop).for_store(active_store).with_stock(store=active_store).order_by("name"))

    if request.method == "POST":
        from_id = request.POST.get("from_store")
        to_id = request.POST.get("to_store")
        notes = request.POST.get("notes") or ""
        dispatch_now = bool(request.POST.get("dispatch_now")) and request.user.role != "cashier"

        pids = request.POST.getlist("product_id")
        qtys = request.POST.getlist("qty")
        rows = [{"product_id": pid, "qty": q} for pid, q in zip(pids, qtys) if pid and q]
        try:
            transfer = create_transfer_request(
                shop,
                request.user,
                from_store_id=int(from_id or 0),
                to_store_id=int(to_id or 0),
                items=rows,
                notes=notes,
                dispatch_now=dispatch_now,
            )
            messages.success(
                request,
                f"Stock transfer {transfer.transfer_no} ({transfer.get_status_display()}) saved.",
            )
            return redirect("transfer_detail", pk=transfer.pk)
        except (TransferError, ValueError) as e:
            messages.error(request, str(e))

    prod_json = [
        {"id": p.pk, "name": p.name, "sku": p.sku, "stock": float(p.stock)}
        for p in products
    ]
    return render(
        request,
        "catalog/transfer_form.html",
        {
            "stores": stores,
            "active_store": active_store,
            "products": products,
            "products_json": json.dumps(prod_json),
            "can_manage": request.user.role != "cashier",
        },
    )


@login_required
def transfer_store_stock(request):
    require_shop(request, module="inventory")
    store_id = request.GET.get("store_id")
    store = get_object_or_404(Store, shop=request.shop, pk=store_id, is_active=True)
    prods = list(Product.objects.filter(shop=request.shop).for_store(store).with_stock(store=store).order_by("name"))
    stocks = {str(p.pk): float(p.stock) for p in prods}
    products = [{"id": p.pk, "name": p.name, "sku": p.sku, "stock": float(p.stock)} for p in prods]
    return JsonResponse({"store_id": store.pk, "stocks": stocks, "products": products})


@login_required
def transfer_detail(request, pk):
    require_shop(request, module="inventory")
    transfer = get_object_or_404(
        StockTransfer.objects.select_related("from_store", "to_store", "requested_by", "dispatched_by", "received_by")
        .prefetch_related("items__product"),
        pk=pk,
        shop=request.shop,
    )
    items = list(transfer.items.all())
    src_stocks = {
        p.pk: p.stock
        for p in Product.objects.filter(
            shop=request.shop, pk__in=[it.product_id for it in items]
        ).with_stock(store=transfer.from_store)
    }
    for it in items:
        it.source_stock = src_stocks.get(it.product_id, Decimal("0.00"))
    return render(
        request,
        "catalog/transfer_detail.html",
        {
            "transfer": transfer,
            "items": items,
            "can_manage": request.user.role != "cashier",
        },
    )


@login_required
@require_POST
def transfer_dispatch(request, pk):
    require_shop(request, manage=True, module="inventory")
    get_object_or_404(StockTransfer, pk=pk, shop=request.shop)
    try:
        transfer = dispatch_transfer(request.shop, pk, request.user)
        messages.success(request, f"Transfer {transfer.transfer_no} dispatched from {transfer.from_store.name}.")
    except TransferError as e:
        messages.error(request, str(e))
    return redirect("transfer_detail", pk=pk)


@login_required
@require_POST
def transfer_receive(request, pk):
    require_shop(request, module="inventory")
    transfer = get_object_or_404(StockTransfer.objects.prefetch_related("items"), pk=pk, shop=request.shop)
    rec_map: dict[int, Decimal] = {}
    try:
        for it in transfer.items.all():
            field = f"qty_received_{it.pk}"
            if field in request.POST:
                rec_map[it.pk] = Decimal(str(request.POST.get(field) or "0"))
            else:
                rec_map[it.pk] = it.qty_requested
        receive_transfer(
            request.shop,
            pk,
            request.user,
            received_quantities=rec_map,
            notes=request.POST.get("notes") or "",
        )
        messages.success(request, f"Stock received into {transfer.to_store.name}.")
    except (InvalidOperation, ValueError):
        messages.error(request, "Enter valid numeric received quantities.")
    except TransferError as e:
        messages.error(request, str(e))
    return redirect("transfer_detail", pk=pk)


@login_required
@require_POST
def transfer_cancel(request, pk):
    require_shop(request, manage=True, module="inventory")
    get_object_or_404(StockTransfer, pk=pk, shop=request.shop)
    try:
        transfer = cancel_transfer(request.shop, pk, request.user, reason=request.POST.get("reason") or "")
        messages.success(request, f"Transfer {transfer.transfer_no} cancelled.")
    except TransferError as e:
        messages.error(request, str(e))
    return redirect("transfer_detail", pk=pk)
