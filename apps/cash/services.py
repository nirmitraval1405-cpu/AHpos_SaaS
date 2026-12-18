from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from django.db import transaction
from django.db.models import Count, DecimalField, Q, Sum
from django.db.models.functions import Coalesce
from django.utils import timezone

from apps.accounts.models import User
from apps.sales.models import Payment, Sale
from apps.settings_app.models import StoreSettings
from apps.tenants.models import Store
from .models import CashAuditLog, CashDenomination, CashMovement, CashShift, ShiftClosing

ZERO = Decimal("0.00")

DEFAULT_DENOMINATIONS = [
    {"kind": "note", "label": "₹500", "value": Decimal("500.00")},
    {"kind": "note", "label": "₹200", "value": Decimal("200.00")},
    {"kind": "note", "label": "₹100", "value": Decimal("100.00")},
    {"kind": "note", "label": "₹50", "value": Decimal("50.00")},
    {"kind": "note", "label": "₹20", "value": Decimal("20.00")},
    {"kind": "note", "label": "₹10", "value": Decimal("10.00")},
    {"kind": "coin", "label": "₹20 Coin", "value": Decimal("20.00")},
    {"kind": "coin", "label": "₹10 Coin", "value": Decimal("10.00")},
    {"kind": "coin", "label": "₹5 Coin", "value": Decimal("5.00")},
    {"kind": "coin", "label": "₹2 Coin", "value": Decimal("2.00")},
    {"kind": "coin", "label": "₹1 Coin", "value": Decimal("1.00")},
]

CASH_IN_REASONS = [
    "Additional Store Float",
    "Cash from Store Owner",
    "Petty Cash Reimbursement",
    "Change Replenishment",
    "Customer Credit / Due Collection",
    "Other",
]

CASH_OUT_REASONS = [
    "Supplier Payment",
    "Store Expense / Petty Cash",
    "Owner Cash Withdrawal",
    "Courier / Delivery Charge",
    "Cash Paid Out",
    "Other",
]


class CashError(Exception):
    pass


def money(value, *, allow_zero=True) -> Decimal:
    try:
        num = Decimal(str(value if value not in (None, "") else "0"))
    except (InvalidOperation, ValueError, TypeError):
        raise CashError("Enter a valid numeric amount.")
    if not num.is_finite() or num < 0:
        raise CashError("Amount cannot be negative.")
    rounded = num.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if not allow_zero and rounded <= ZERO:
        raise CashError("Amount must be greater than zero.")
    return rounded


def get_denominations_config(store_cfg: StoreSettings | None = None) -> list[dict]:
    custom = getattr(store_cfg, "custom_denominations", None) if store_cfg else None
    if isinstance(custom, list) and custom:
        rows = []
        for row in custom:
            try:
                val = money(row.get("value"), allow_zero=False)
                kind = row.get("kind") if row.get("kind") in ("note", "coin", "custom") else "custom"
                label = str(row.get("label") or val)[:20]
                rows.append({"kind": kind, "label": label, "value": val})
            except CashError:
                continue
        if rows:
            return rows
    return [dict(item) for item in DEFAULT_DENOMINATIONS]


def parse_denominations(raw_counts: dict | list | None, store_cfg: StoreSettings | None = None) -> tuple[list[dict], Decimal]:
    """Compute exact physical denomination subtotals and total on the server."""
    cfg_rows = get_denominations_config(store_cfg)
    parsed_rows = []
    total = ZERO

    counts_by_key: dict[str, int] = {}
    if isinstance(raw_counts, dict):
        for k, v in raw_counts.items():
            try:
                qty = int(v or 0)
            except (TypeError, ValueError):
                raise CashError("Denomination quantity must be a whole number.")
            if qty < 0:
                raise CashError("Denomination quantity cannot be negative.")
            counts_by_key[str(k)] = qty
    elif isinstance(raw_counts, list):
        for idx, item in enumerate(raw_counts):
            if isinstance(item, dict):
                key = str(item.get("key") or f"{item.get('kind', 'note')}:{item.get('value', '')}")
                try:
                    qty = int(item.get("quantity", item.get("qty", 0)) or 0)
                except (TypeError, ValueError):
                    raise CashError("Denomination quantity must be a whole number.")
                if qty < 0:
                    raise CashError("Denomination quantity cannot be negative.")
                counts_by_key[key] = qty
            else:
                try:
                    qty = int(item or 0)
                except (TypeError, ValueError):
                    raise CashError("Denomination quantity must be a whole number.")
                if idx < len(cfg_rows):
                    key = f"{cfg_rows[idx]['kind']}:{cfg_rows[idx]['value']}"
                    counts_by_key[key] = max(0, qty)

    for row in cfg_rows:
        key = f"{row['kind']}:{row['value']}"
        alt_key = f"{row['kind']}_{str(row['value']).replace('.', '_')}"
        qty = counts_by_key.get(key, counts_by_key.get(alt_key, counts_by_key.get(row["label"], 0)))
        subtotal = (row["value"] * Decimal(qty)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        total += subtotal
        parsed_rows.append({
            "kind": row["kind"],
            "label": row["label"],
            "denomination_value": row["value"],
            "quantity": qty,
            "subtotal": subtotal,
        })
    return parsed_rows, total.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _next_shift_code(shop) -> str:
    prefix = "SH-"
    existing = CashShift.objects.filter(shop=shop, shift_code__startswith=prefix).values_list("shift_code", flat=True)
    max_num = 0
    for code in existing:
        tail = code[len(prefix):]
        if tail.isdigit():
            max_num = max(max_num, int(tail))
    return f"{prefix}{max_num + 1:05d}"


def _next_movement_ref(shop) -> str:
    prefix = "CM-"
    existing = CashMovement.objects.filter(shop=shop, reference_no__startswith=prefix).values_list("reference_no", flat=True)
    max_num = 0
    for ref in existing:
        tail = ref[len(prefix):]
        if tail.isdigit():
            max_num = max(max_num, int(tail))
    return f"{prefix}{max_num + 1:05d}"


def _can_manage_other_cashiers(user: User) -> bool:
    return user.role in (User.Role.OWNER, User.Role.ADMIN, User.Role.MANAGER) or user.has_module_perm("cash_audit")


def active_shift_for_checkout(shop, store: Store, user: User) -> CashShift | None:
    """Resolve active open shift for billing (cashier's own open shift, or store open shift)."""
    own = (
        CashShift.objects.filter(shop=shop, store=store, cashier=user, status=CashShift.Status.OPEN)
        .order_by("-opened_at", "-id")
        .first()
    )
    if own:
        return own
    return (
        CashShift.objects.filter(shop=shop, store=store, status=CashShift.Status.OPEN)
        .order_by("-opened_at", "-id")
        .first()
    )


def _net_movement_sum(shift: CashShift, mtype: str) -> Decimal:
    agg = CashMovement.objects.filter(shift=shift, movement_type=mtype).aggregate(
        pos=Coalesce(Sum("amount", filter=Q(is_reversal=False)), ZERO),
        rev=Coalesce(Sum("amount", filter=Q(is_reversal=True)), ZERO),
    )
    return (agg["pos"] - agg["rev"]).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def calculate_shift_summary(shift: CashShift) -> dict:
    """Calculate authoritative Decimal cash and non-cash breakdown for a shift."""
    payment_rows = (
        Payment.objects.filter(sale__shop=shift.shop, sale__shift=shift)
        .values("mode")
        .annotate(total=Coalesce(Sum("amount"), ZERO), txns=Count("id"))
    )
    by_mode = {}
    cash_sales = ZERO
    non_cash_sales = ZERO
    for r in payment_rows:
        amt = (r["total"] or ZERO).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        by_mode[r["mode"]] = {"amount": amt, "txns": r["txns"]}
        if r["mode"] == "cash":
            cash_sales += amt
        else:
            non_cash_sales += amt

    cash_in = _net_movement_sum(shift, CashMovement.MovementType.CASH_IN)
    credit_receipts = _net_movement_sum(shift, CashMovement.MovementType.CREDIT_RECEIPT)
    cash_refunds = _net_movement_sum(shift, CashMovement.MovementType.CASH_REFUND)
    cash_out = _net_movement_sum(shift, CashMovement.MovementType.CASH_OUT)
    cash_paid_out = _net_movement_sum(shift, CashMovement.MovementType.CASH_PAID_OUT)
    adjustments = _net_movement_sum(shift, CashMovement.MovementType.ADJUSTMENT)

    expected_cash = (
        shift.opening_float
        + cash_sales
        + cash_in
        + credit_receipts
        + adjustments
        - cash_refunds
        - cash_out
        - cash_paid_out
    ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    sale_stats = Sale.objects.filter(shop=shift.shop, shift=shift).aggregate(
        total_bills=Count("id", filter=Q(is_void=False)),
        void_bills=Count("id", filter=Q(is_void=True)),
        gross_total=Coalesce(Sum("total", filter=Q(is_void=False)), ZERO),
    )

    return {
        "opening_float": shift.opening_float,
        "cash_sales": cash_sales,
        "cash_in": cash_in,
        "credit_receipts": credit_receipts,
        "cash_refunds": cash_refunds,
        "cash_out": cash_out,
        "cash_paid_out": cash_paid_out,
        "adjustments": adjustments,
        "other_cash_receipts": credit_receipts,
        "non_cash_sales": non_cash_sales,
        "payment_modes": by_mode,
        "expected_cash": expected_cash,
        "total_bills": sale_stats["total_bills"],
        "void_bills": sale_stats["void_bills"],
        "gross_total": sale_stats["gross_total"],
    }


@transaction.atomic
def open_shift(
    shop,
    store: Store,
    actor: User,
    *,
    cashier: User | None = None,
    opening_float=0,
    denominations=None,
    notes: str = "",
) -> CashShift:
    target_cashier = cashier or actor
    if target_cashier.shop_id != shop.pk:
        raise CashError("Selected cashier does not belong to this business.")
    if target_cashier.pk != actor.pk and not _can_manage_other_cashiers(actor):
        raise CashError("Only authorized managers or owners can open a shift for another cashier.")

    cfg = StoreSettings.for_store(store)
    if not cfg.enable_opening_cash:
        raise CashError("Opening cash shifts are disabled in Store Settings.")

    # Serialize concurrent shift creation on store row
    Store.objects.select_for_update().get(pk=store.pk)
    if not cfg.allow_multiple_open_shifts:
        existing_same = CashShift.objects.filter(
            shop=shop, store=store, cashier=target_cashier, status__in=(CashShift.Status.OPEN, CashShift.Status.CLOSING)
        ).first()
        if existing_same:
            raise CashError(
                f"{target_cashier.get_full_name() or target_cashier.username} already has an open shift ({existing_same.shift_code}) in {store.name}."
            )

    parsed_denoms, denom_total = parse_denominations(denominations, cfg)
    has_denom_qty = any(d["quantity"] > 0 for d in parsed_denoms)
    float_amt = denom_total if has_denom_qty else money(opening_float)

    denom_snapshot = [
        {
            "kind": d["kind"],
            "label": d["label"],
            "value": str(d["denomination_value"]),
            "quantity": d["quantity"],
            "subtotal": str(d["subtotal"]),
        }
        for d in parsed_denoms
        if d["quantity"] > 0
    ]

    shift = CashShift.objects.create(
        shop=shop,
        store=store,
        cashier=target_cashier,
        opened_by=actor,
        shift_code=_next_shift_code(shop),
        opening_float=float_amt,
        opening_denominations=denom_snapshot,
        opening_notes=(notes or "").strip(),
        status=CashShift.Status.OPEN,
    )
    CashAuditLog.objects.create(
        shop=shop,
        shift=shift,
        user=actor,
        action="shift_opened",
        previous_value={},
        new_value={"opening_float": str(float_amt), "cashier": target_cashier.username, "store": store.name},
        reason=(notes or "").strip() or "Shift started",
    )
    return shift


@transaction.atomic
def adjust_opening_float(shop, shift_id: int, actor: User, new_amount, reason: str) -> CashShift:
    if not (actor.role in (User.Role.OWNER, User.Role.ADMIN) or actor.has_module_perm("cash_reopen")):
        raise CashError("Only authorized admins or owners can modify an opening balance after shift start.")
    shift = CashShift.objects.select_for_update().get(shop=shop, pk=shift_id)
    if shift.status == CashShift.Status.CLOSED:
        raise CashError("Cannot adjust opening balance on a closed shift.")
    clean_reason = (reason or "").strip()
    if not clean_reason:
        raise CashError("An audit reason is required to change the opening balance.")
    new_amt = money(new_amount)
    prev = shift.opening_float
    if prev == new_amt:
        return shift
    shift.opening_float = new_amt
    shift.save(update_fields=["opening_float"])
    CashAuditLog.objects.create(
        shop=shop,
        shift=shift,
        user=actor,
        action="opening_adjusted",
        previous_value={"opening_float": str(prev)},
        new_value={"opening_float": str(new_amt)},
        reason=clean_reason,
    )
    return shift


@transaction.atomic
def record_movement(
    shop,
    shift: CashShift,
    actor: User,
    *,
    movement_type: str,
    amount,
    reason: str = "",
    notes: str = "",
    reference_sale=None,
) -> CashMovement:
    locked_shift = CashShift.objects.select_for_update().get(shop=shop, pk=shift.pk)
    if locked_shift.status != CashShift.Status.OPEN:
        raise CashError("Cash movements can only be recorded on an open shift.")
    if actor.pk != locked_shift.cashier_id and not _can_manage_other_cashiers(actor):
        raise CashError("You can only record cash movements on your own active shift.")

    valid_types = {choice[0] for choice in CashMovement.MovementType.choices}
    if movement_type not in valid_types:
        raise CashError("Invalid cash movement type.")

    cfg = StoreSettings.for_store(locked_shift.store)
    if movement_type == CashMovement.MovementType.CASH_IN and not cfg.enable_cash_in:
        raise CashError("Cash In is disabled in Store Settings.")
    if movement_type in (CashMovement.MovementType.CASH_OUT, CashMovement.MovementType.CASH_PAID_OUT) and not cfg.enable_cash_out:
        raise CashError("Cash Out is disabled in Store Settings.")

    amt = money(amount, allow_zero=False)
    clean_reason = (reason or "").strip()
    if movement_type in (CashMovement.MovementType.CASH_OUT, CashMovement.MovementType.CASH_PAID_OUT) and cfg.require_cash_out_reason and not clean_reason:
        raise CashError("A reason is required for Cash Out transactions.")
    if not clean_reason:
        clean_reason = dict(CashMovement.MovementType.choices).get(movement_type, "Cash transaction")

    mv = CashMovement.objects.create(
        shop=shop,
        store=locked_shift.store,
        shift=locked_shift,
        reference_no=_next_movement_ref(shop),
        movement_type=movement_type,
        amount=amt,
        reason=clean_reason[:120],
        notes=(notes or "").strip(),
        created_by=actor,
        reference_sale=reference_sale,
    )
    CashAuditLog.objects.create(
        shop=shop,
        shift=locked_shift,
        user=actor,
        action=movement_type,
        previous_value={},
        new_value={"reference_no": mv.reference_no, "amount": str(amt), "reason": mv.reason},
        reason=mv.reason,
    )
    return mv


@transaction.atomic
def reverse_movement(shop, movement_id: int, actor: User, reason: str) -> CashMovement:
    if not _can_manage_other_cashiers(actor):
        raise CashError("Cashiers cannot reverse completed cash movements. Ask a manager or owner.")
    orig = CashMovement.objects.select_for_update().select_related("shift").get(shop=shop, pk=movement_id)
    if orig.shift.status != CashShift.Status.OPEN:
        raise CashError("Cannot reverse movements after the shift is closed.")
    if orig.is_reversal:
        raise CashError("Cannot reverse an already reversed entry.")
    if orig.reversals.exists():
        raise CashError("This cash movement has already been reversed.")
    clean_reason = (reason or "").strip()
    if not clean_reason:
        raise CashError("Please provide a reason for reversing this cash entry.")

    rev = CashMovement.objects.create(
        shop=shop,
        store=orig.store,
        shift=orig.shift,
        reference_no=_next_movement_ref(shop),
        movement_type=orig.movement_type,
        amount=orig.amount,
        reason=f"Reversal of {orig.reference_no}: {clean_reason}"[:120],
        notes=clean_reason,
        created_by=actor,
        is_reversal=True,
        reverses=orig,
    )
    CashAuditLog.objects.create(
        shop=shop,
        shift=orig.shift,
        user=actor,
        action="movement_reversed",
        previous_value={"reference_no": orig.reference_no, "amount": str(orig.amount)},
        new_value={"reversal_ref": rev.reference_no},
        reason=clean_reason,
    )
    return rev


@transaction.atomic
def begin_shift_closing(shop, shift_id: int, actor: User) -> CashShift:
    shift = CashShift.objects.select_for_update().get(shop=shop, pk=shift_id)
    if shift.status == CashShift.Status.CLOSED:
        raise CashError("This shift is already closed.")
    if actor.pk != shift.cashier_id and not _can_manage_other_cashiers(actor):
        raise CashError("You do not have permission to close this shift.")
    if shift.has_pending_ops:
        raise CashError("Cannot start closing while POS payment operations are pending.")
    if shift.status == CashShift.Status.OPEN:
        shift.status = CashShift.Status.CLOSING
        shift.save(update_fields=["status"])
        CashAuditLog.objects.create(
            shop=shop,
            shift=shift,
            user=actor,
            action="shift_closing_started",
            previous_value={"status": CashShift.Status.OPEN},
            new_value={"status": CashShift.Status.CLOSING},
            reason="Entered EOD closing workflow",
        )
    return shift


@transaction.atomic
def close_shift(
    shop,
    shift_id: int,
    actor: User,
    *,
    denominations=None,
    counted_cash=None,
    closing_notes: str = "",
    variance_reason: str = "",
) -> ShiftClosing:
    shift = CashShift.objects.select_for_update().select_related("store").get(shop=shop, pk=shift_id)
    if shift.status == CashShift.Status.CLOSED or ShiftClosing.objects.filter(shift=shift).exists():
        raise CashError("This shift has already been closed.")
    if shift.has_pending_ops:
        raise CashError("Cannot close shift while POS payment operations are still pending.")
    if actor.pk != shift.cashier_id and not _can_manage_other_cashiers(actor):
        raise CashError("You do not have permission to close another cashier's shift.")

    cfg = StoreSettings.for_store(shift.store)
    summary = calculate_shift_summary(shift)
    expected = summary["expected_cash"]

    parsed_denoms, denom_total = parse_denominations(denominations, cfg)
    has_denoms = any(d["quantity"] > 0 for d in parsed_denoms)
    if has_denoms:
        physical = denom_total
    elif counted_cash not in (None, ""):
        physical = money(counted_cash)
    else:
        physical = denom_total

    variance = (physical - expected).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if variance == ZERO:
        var_status = ShiftClosing.VarianceStatus.BALANCED
        rev_status = ShiftClosing.ReviewStatus.APPROVED
    elif variance > ZERO:
        var_status = ShiftClosing.VarianceStatus.OVER
        rev_status = ShiftClosing.ReviewStatus.REQUIRES_REVIEW if cfg.enable_cash_difference else ShiftClosing.ReviewStatus.APPROVED
    else:
        var_status = ShiftClosing.VarianceStatus.SHORT
        rev_status = ShiftClosing.ReviewStatus.REQUIRES_REVIEW if cfg.enable_cash_difference else ShiftClosing.ReviewStatus.APPROVED

    clean_notes = (closing_notes or "").strip()
    clean_var_reason = (variance_reason or "").strip()
    if variance != ZERO and cfg.enable_cash_difference and not (clean_var_reason or clean_notes):
        raise CashError("Cash variance detected. Please enter a closing explanation / reason.")

    now = timezone.now()
    closing = ShiftClosing.objects.create(
        shop=shop,
        shift=shift,
        opening_float=summary["opening_float"],
        cash_sales=summary["cash_sales"],
        cash_in=summary["cash_in"],
        credit_receipts=summary["credit_receipts"],
        cash_refunds=summary["cash_refunds"],
        cash_out=summary["cash_out"],
        cash_paid_out=summary["cash_paid_out"],
        non_cash_sales=summary["non_cash_sales"],
        expected_cash=expected,
        counted_cash=physical,
        variance=variance,
        variance_status=var_status,
        closing_notes=clean_notes,
        variance_reason=clean_var_reason or clean_notes,
        closed_by=actor,
        closed_at=now,
        review_status=rev_status,
    )

    CashDenomination.objects.bulk_create([
        CashDenomination(closing=closing, **row)
        for row in parsed_denoms
    ])

    shift.status = CashShift.Status.CLOSED
    shift.closed_at = now
    shift.save(update_fields=["status", "closed_at"])

    CashAuditLog.objects.create(
        shop=shop,
        shift=shift,
        user=actor,
        action="shift_closed",
        previous_value={"status": CashShift.Status.OPEN},
        new_value={
            "status": CashShift.Status.CLOSED,
            "expected_cash": str(expected),
            "counted_cash": str(physical),
            "variance": str(variance),
            "variance_status": var_status,
        },
        reason=clean_var_reason or clean_notes or "Shift closed",
    )
    return closing


@transaction.atomic
def review_closing(shop, closing_id: int, reviewer: User, review_notes: str = "") -> ShiftClosing:
    if not _can_manage_other_cashiers(reviewer):
        raise CashError("Only admins, owners, or managers can approve shift variances.")
    closing = ShiftClosing.objects.select_for_update().select_related("shift").get(shop=shop, pk=closing_id)
    prev = closing.review_status
    closing.review_status = ShiftClosing.ReviewStatus.REVIEWED
    closing.reviewed_by = reviewer
    closing.reviewed_at = timezone.now()
    closing.review_notes = (review_notes or "").strip()
    closing.save(update_fields=["review_status", "reviewed_by", "reviewed_at", "review_notes"])

    CashAuditLog.objects.create(
        shop=shop,
        shift=closing.shift,
        user=reviewer,
        action="variance_reviewed",
        previous_value={"review_status": prev},
        new_value={"review_status": closing.review_status},
        reason=closing.review_notes or "Reviewed by admin",
    )
    return closing


@transaction.atomic
def reopen_shift(shop, shift_id: int, actor: User, reason: str) -> CashShift:
    if not (actor.role in (User.Role.OWNER, User.Role.ADMIN) or actor.has_module_perm("cash_reopen")):
        raise CashError("Cashiers cannot reopen closed shifts. Admin authorization is required.")
    shift = CashShift.objects.select_for_update().get(shop=shop, pk=shift_id)
    if shift.status != CashShift.Status.CLOSED:
        raise CashError("Only closed shifts can be reopened.")
    clean_reason = (reason or "").strip()
    if not clean_reason:
        raise CashError("A reason is mandatory to reopen a closed shift.")

    cfg = StoreSettings.for_store(shift.store)
    if not cfg.allow_multiple_open_shifts:
        other = CashShift.objects.filter(
            shop=shop, store=shift.store, cashier=shift.cashier, status__in=(CashShift.Status.OPEN, CashShift.Status.CLOSING)
        ).exclude(pk=shift.pk).first()
        if other:
            raise CashError(
                f"Cannot reopen {shift.shift_code}: cashier already has active shift {other.shift_code}."
            )

    prev_closing = getattr(shift, "closing", None)
    prev_snapshot = {
        "expected_cash": str(prev_closing.expected_cash),
        "counted_cash": str(prev_closing.counted_cash),
        "variance": str(prev_closing.variance),
    } if prev_closing else {}
    if prev_closing:
        prev_closing.delete()

    shift.status = CashShift.Status.OPEN
    shift.closed_at = None
    shift.save(update_fields=["status", "closed_at"])

    CashAuditLog.objects.create(
        shop=shop,
        shift=shift,
        user=actor,
        action="shift_reopened",
        previous_value={"status": CashShift.Status.CLOSED, **prev_snapshot},
        new_value={"status": CashShift.Status.OPEN},
        reason=clean_reason,
    )
    return shift


def build_cashier_audit(shop, closings_qs) -> list[dict]:
    """Factual, non-judgmental cashier-wise cash handling & reconciliation aggregates."""
    by_cashier: dict[int, dict] = {}
    for cl in closings_qs.select_related("shift__cashier"):
        c = cl.shift.cashier
        entry = by_cashier.setdefault(
            c.pk,
            {
                "cashier_id": c.pk,
                "cashier_name": c.get_full_name() or c.username,
                "username": c.username,
                "shifts_closed": 0,
                "total_cash_handled": ZERO,
                "total_shortage": ZERO,
                "total_excess": ZERO,
                "variance_shifts": 0,
                "net_variance": ZERO,
            },
        )
        entry["shifts_closed"] += 1
        entry["total_cash_handled"] += cl.counted_cash
        entry["net_variance"] += cl.variance
        if cl.variance < ZERO:
            entry["total_shortage"] += abs(cl.variance)
            entry["variance_shifts"] += 1
        elif cl.variance > ZERO:
            entry["total_excess"] += cl.variance
            entry["variance_shifts"] += 1

    rows = []
    for row in by_cashier.values():
        cnt = row["shifts_closed"]
        row["avg_variance"] = (row["net_variance"] / Decimal(cnt)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) if cnt else ZERO
        rows.append(row)
    rows.sort(key=lambda r: r["total_cash_handled"], reverse=True)
    return rows
