from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from django.db import transaction
from django.db.models import F

from apps.accounts.models import User
from apps.settings_app.models import StoreSettings
from apps.tenants.models import Store
from .models import Customer, CustomerCreditLedger, LoyaltyTransaction

ZERO = Decimal("0.00")


class PartyError(Exception):
    pass


def parse_money(val) -> Decimal:
    try:
        num = Decimal(str(val if val not in (None, "") else "0"))
    except (InvalidOperation, ValueError, TypeError):
        raise PartyError("Enter a valid numeric amount.")
    if not num.is_finite() or num <= ZERO:
        raise PartyError("Payment amount must be greater than zero.")
    return num.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _next_credit_ref(shop, prefix="DP") -> str:
    full = f"{prefix}-"
    existing = CustomerCreditLedger.objects.filter(shop=shop, reference_no__startswith=full).values_list("reference_no", flat=True)
    max_num = 0
    for code in existing:
        tail = code[len(full):]
        if tail.isdigit():
            max_num = max(max_num, int(tail))
    return f"{full}{max_num + 1:05d}"


@transaction.atomic
def collect_customer_payment(
    shop,
    customer_id: int,
    actor: User,
    *,
    amount,
    payment_mode: str = "cash",
    store: Store | None = None,
    note: str = "",
) -> CustomerCreditLedger:
    from apps.sales.models import Sale

    store = store or Store.for_shop(shop)
    cfg = StoreSettings.for_store(store)
    amt = parse_money(amount)

    mode = (payment_mode or "cash").strip().lower()
    if mode == "credit":
        raise PartyError("Credit cannot be used to settle an existing credit balance.")
    allowed = set(cfg.enabled_payment_modes()) - {"credit"}
    if allowed and mode not in allowed:
        raise PartyError(f"Payment mode '{mode}' is disabled for this store.")

    customer = Customer.objects.select_for_update().get(shop=shop, pk=customer_id)
    if customer.credit_balance <= ZERO:
        raise PartyError(f"{customer.name} has no outstanding credit balance.")
    if amt > customer.credit_balance:
        raise PartyError(f"Amount (₹{amt}) exceeds current due balance (₹{customer.credit_balance}).")

    remaining = amt
    first_sale = None
    open_sales = Sale.objects.select_for_update().filter(
        shop=shop, customer=customer, is_void=False, due_amount__gt=ZERO
    ).order_by("id")
    for sale in open_sales:
        if remaining <= ZERO:
            break
        if first_sale is None:
            first_sale = sale
        apply_amt = min(remaining, sale.due_amount)
        sale.paid_amount = (sale.paid_amount + apply_amt).quantize(Decimal("0.01"))
        sale.due_amount = (sale.due_amount - apply_amt).quantize(Decimal("0.01"))
        sale.save(update_fields=["paid_amount", "due_amount"])
        remaining -= apply_amt

    customer.credit_balance = (customer.credit_balance - amt).quantize(Decimal("0.01"))
    customer.save(update_fields=["credit_balance"])

    ref = _next_credit_ref(shop, "DP")
    entry = CustomerCreditLedger.objects.create(
        shop=shop,
        store=store,
        customer=customer,
        sale=first_sale,
        entry_type=CustomerCreditLedger.EntryType.PAYMENT,
        delta=-amt,
        balance_after=customer.credit_balance,
        payment_mode=mode,
        reference_no=ref,
        note=(note or "").strip() or f"Due settlement via {mode.upper()}",
        created_by=actor,
    )

    if mode == "cash":
        from apps.cash.models import CashMovement
        from apps.cash.services import active_shift_for_checkout, record_movement

        shift = active_shift_for_checkout(shop, store, actor)
        if shift is not None:
            record_movement(
                shop,
                shift,
                actor,
                movement_type=CashMovement.MovementType.CREDIT_RECEIPT,
                amount=amt,
                reason=f"Customer due received: {customer.name} ({ref})",
                notes=(note or "").strip(),
            )

    return entry


@transaction.atomic
def adjust_loyalty_points(
    shop,
    customer_id: int,
    actor: User,
    *,
    delta: int,
    note: str = "",
) -> LoyaltyTransaction:
    customer = Customer.objects.select_for_update().get(shop=shop, pk=customer_id)
    if delta == 0:
        raise PartyError("Point adjustment must be non-zero.")
    new_bal = customer.loyalty_points + delta
    if new_bal < 0:
        raise PartyError("Customer loyalty balance cannot become negative.")
    customer.loyalty_points = new_bal
    customer.save(update_fields=["loyalty_points"])
    return LoyaltyTransaction.objects.create(
        shop=shop,
        customer=customer,
        points_delta=delta,
        balance_after=new_bal,
        note=(note or "").strip() or "Manual points adjustment",
        created_by=actor,
    )
