from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from django.db import transaction
from django.utils import timezone

from apps.accounts.models import User
from apps.settings_app.models import StoreSettings
from apps.tenants.models import Store
from .models import Product, StockMovement, StockTransfer, StockTransferItem

ZERO = Decimal("0.00")


class TransferError(Exception):
    pass


def _parse_qty(val, *, allow_zero=False) -> Decimal:
    try:
        q = Decimal(str(val if val not in (None, "") else "0"))
    except (InvalidOperation, ValueError, TypeError):
        raise TransferError("Enter a valid numeric quantity.")
    if not q.is_finite() or (q < ZERO if allow_zero else q <= ZERO):
        raise TransferError("Quantity must be greater than zero." if not allow_zero else "Quantity cannot be negative.")
    return q.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _next_transfer_no(shop) -> str:
    prefix = "TRF-"
    existing = StockTransfer.objects.filter(shop=shop, transfer_no__startswith=prefix).values_list("transfer_no", flat=True)
    max_num = 0
    for code in existing:
        tail = code[len(prefix):]
        if tail.isdigit():
            max_num = max(max_num, int(tail))
    return f"{prefix}{max_num + 1:05d}"


@transaction.atomic
def create_transfer_request(
    shop,
    user: User,
    *,
    from_store_id: int,
    to_store_id: int,
    items: list[dict],
    notes: str = "",
    dispatch_now: bool = False,
) -> StockTransfer:
    from_store = Store.objects.filter(shop=shop, pk=from_store_id, is_active=True).first()
    to_store = Store.objects.filter(shop=shop, pk=to_store_id, is_active=True).first()
    if not from_store or not to_store:
        raise TransferError("Select valid active source and destination branches.")
    if from_store.pk == to_store.pk:
        raise TransferError("Source and destination branches must be different.")

    aggregated: dict[int, Decimal] = {}
    for row in items or []:
        pid_raw = row.get("product") or row.get("product_id")
        if not pid_raw:
            continue
        try:
            pid = int(pid_raw)
        except (TypeError, ValueError):
            raise TransferError("Invalid product selected.")
        qty = _parse_qty(row.get("qty"))
        aggregated[pid] = (aggregated.get(pid, ZERO) + qty).quantize(Decimal("0.01"))

    if not aggregated:
        raise TransferError("Add at least one product and quantity to transfer.")

    products = {
        p.pk: p
        for p in Product.objects.select_for_update().filter(shop=shop, pk__in=aggregated.keys()).order_by("pk")
    }
    if len(products) != len(aggregated):
        raise TransferError("One or more selected products were not found.")

    transfer = StockTransfer.objects.create(
        shop=shop,
        transfer_no=_next_transfer_no(shop),
        from_store=from_store,
        to_store=to_store,
        status=StockTransfer.Status.REQUESTED,
        notes=(notes or "").strip(),
        requested_by=user,
    )
    for pid, qty in aggregated.items():
        StockTransferItem.objects.create(transfer=transfer, product=products[pid], qty_requested=qty)

    if dispatch_now:
        return dispatch_transfer(shop, transfer.pk, user)
    return transfer


@transaction.atomic
def dispatch_transfer(shop, transfer_id: int, user: User) -> StockTransfer:
    transfer = StockTransfer.objects.select_for_update().select_related("from_store", "to_store").get(
        shop=shop, pk=transfer_id
    )
    if transfer.status != StockTransfer.Status.REQUESTED:
        raise TransferError("Only requested transfers can be dispatched.")

    src_cfg = StoreSettings.for_store(transfer.from_store)
    items = list(transfer.items.select_related("product").order_by("id"))
    if not items:
        raise TransferError("Cannot dispatch an empty transfer.")

    product_ids = [it.product_id for it in items]
    stock_map = {
        p.pk: p.stock
        for p in Product.objects.select_for_update().filter(shop=shop, pk__in=product_ids).with_stock(store=transfer.from_store)
    }

    for it in items:
        avail = stock_map.get(it.product_id, ZERO)
        if src_cfg.stock_management_enabled and not src_cfg.allow_negative_stock and it.qty_requested > avail:
            raise TransferError(
                f"Insufficient stock for {it.product.name} in {transfer.from_store.name} "
                f"(Available: {avail:g}, Requested: {it.qty_requested:g})."
            )

    dest_label = transfer.to_store.code or transfer.to_store.name
    for it in items:
        StockMovement.objects.create(
            shop=shop,
            store=transfer.from_store,
            product=it.product,
            qty=-it.qty_requested,
            kind=StockMovement.Kind.TRANSFER_OUT,
            note=f"{transfer.transfer_no} → {dest_label}"[:200],
        )

    transfer.status = StockTransfer.Status.IN_TRANSIT
    transfer.dispatched_by = user
    transfer.dispatched_at = timezone.now()
    transfer.save(update_fields=["status", "dispatched_by", "dispatched_at"])
    return transfer


@transaction.atomic
def receive_transfer(
    shop,
    transfer_id: int,
    user: User,
    *,
    received_quantities: dict[int, Decimal] | None = None,
    notes: str = "",
) -> StockTransfer:
    transfer = StockTransfer.objects.select_for_update().select_related("from_store", "to_store").get(
        shop=shop, pk=transfer_id
    )
    if transfer.status != StockTransfer.Status.IN_TRANSIT:
        raise TransferError("Only in-transit transfers can be received.")

    items = list(transfer.items.select_related("product").order_by("id"))
    total_rec = ZERO
    parsed_map: dict[int, Decimal] = {}
    for it in items:
        raw_val = received_quantities.get(it.pk, it.qty_requested) if received_quantities is not None else it.qty_requested
        qty_rec = _parse_qty(raw_val, allow_zero=True)
        if qty_rec > it.qty_requested:
            raise TransferError(
                f"Received qty for {it.product.name} ({qty_rec:g}) cannot exceed dispatched qty ({it.qty_requested:g})."
            )
        parsed_map[it.pk] = qty_rec
        total_rec += qty_rec

    if total_rec <= ZERO:
        raise TransferError("At least one item must have received quantity greater than zero.")

    src_label = transfer.from_store.code or transfer.from_store.name
    short_notes = []
    for it in items:
        qty_rec = parsed_map[it.pk]
        it.qty_received = qty_rec
        it.save(update_fields=["qty_received"])
        if qty_rec > ZERO:
            StockMovement.objects.create(
                shop=shop,
                store=transfer.to_store,
                product=it.product,
                qty=qty_rec,
                kind=StockMovement.Kind.TRANSFER_IN,
                note=f"{transfer.transfer_no} ← {src_label}"[:200],
            )
        if qty_rec < it.qty_requested:
            short_notes.append(f"{it.product.name}: {qty_rec:g}/{it.qty_requested:g}")

    note_clean = (notes or "").strip()
    if short_notes:
        extra = "Short received: " + ", ".join(short_notes)
        note_clean = f"{note_clean}\n{extra}".strip() if note_clean else extra
    if note_clean:
        transfer.notes = f"{transfer.notes}\n{note_clean}".strip() if transfer.notes else note_clean

    transfer.status = StockTransfer.Status.RECEIVED
    transfer.received_by = user
    transfer.received_at = timezone.now()
    transfer.save(update_fields=["status", "received_by", "received_at", "notes"])
    return transfer


@transaction.atomic
def cancel_transfer(shop, transfer_id: int, user: User, *, reason: str = "") -> StockTransfer:
    transfer = StockTransfer.objects.select_for_update().select_related("from_store", "to_store").get(
        shop=shop, pk=transfer_id
    )
    if transfer.status == StockTransfer.Status.RECEIVED:
        raise TransferError("Received transfers cannot be cancelled.")
    if transfer.status == StockTransfer.Status.CANCELLED:
        return transfer

    if transfer.status == StockTransfer.Status.IN_TRANSIT:
        for it in transfer.items.select_related("product").all():
            StockMovement.objects.create(
                shop=shop,
                store=transfer.from_store,
                product=it.product,
                qty=it.qty_requested,
                kind=StockMovement.Kind.TRANSFER_IN,
                note=f"Cancelled {transfer.transfer_no}"[:200],
            )

    clean_reason = (reason or "").strip()
    if clean_reason:
        tag = f"Cancelled by {user.username}: {clean_reason}"
        transfer.notes = f"{transfer.notes}\n{tag}".strip() if transfer.notes else tag

    transfer.status = StockTransfer.Status.CANCELLED
    transfer.save(update_fields=["status", "notes"])
    return transfer
