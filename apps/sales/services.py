from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from django.db import transaction
from django.utils import timezone

from apps.catalog.models import Product, StockMovement
from apps.parties.models import Customer
from apps.settings_app.models import StoreSettings
from apps.tenants.models import Store
from .models import InvoiceSequence, Payment, Sale, SaleItem


class SaleError(Exception):
    pass


def money(value):
    try:
        number = Decimal(str(value))
        if not number.is_finite() or number < 0:
            raise SaleError("Invalid number.")
        return number.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except InvalidOperation:
        raise SaleError("Invalid number.")


def financial_year():
    today = timezone.localdate()
    start = today.year if today.month >= 4 else today.year - 1
    return f"{start % 100:02d}-{(start + 1) % 100:02d}"


@transaction.atomic
def create_sale(shop, user, data, store=None):
    store = store or Store.for_shop(shop)
    cfg = StoreSettings.for_store(store)
    from apps.cash.services import active_shift_for_checkout
    active_shift = active_shift_for_checkout(shop, store, user)
    year = financial_year()
    # Locking this row makes bills in one branch go one at a time
    seq, seq_created = InvoiceSequence.objects.select_for_update().get_or_create(shop=shop, store=store, year=year)
    if seq_created and store.is_main:
        legacy_seq = InvoiceSequence.objects.filter(shop=shop, store__isnull=True, year=year).first()
        if legacy_seq and legacy_seq.last_no > 0:
            seq.last_no = legacy_seq.last_no
            legacy_seq.delete()

    old = Sale.objects.filter(shop=shop, key=data["key"]).first()
    if old:
        try:
            tendered = [money(p["amount"]) for p in data.get("payments", [])]
            received = sum(tendered, Decimal("0.00"))
            if received >= old.total:
                old._received = received
                old._change = received - old.total
                return old
        except (SaleError, KeyError, TypeError):
            pass
        old._received = old.total
        old._change = Decimal("0.00")
        return old

    wanted = {}
    new_price = {}
    for row in data["items"]:
        qty = money(row["qty"])
        if qty <= 0:
            raise SaleError("Quantity must be more than 0.")
        pid = int(row["product"])
        wanted[pid] = wanted.get(pid, 0) + qty
        if row.get("price") is not None:
            new_price[int(row["product"])] = money(row["price"])
    if not wanted:
        raise SaleError("The bill is empty.")
    if cfg.require_opening_cash and active_shift is None:
        raise SaleError("Opening cash float is required. Please start a cash shift before billing.")

    products = {p.pk: p for p in Product.objects.select_for_update()
                .filter(shop=shop, pk__in=wanted).order_by("pk")}
    if len(products) != len(wanted):
        raise SaleError("Product not found.")

    for pid, price in new_price.items():
        if price != products[pid].sell_price:
            if user.role == "cashier":
                raise SaleError("Only a manager or owner can change prices.")
            products[pid].sell_price = price   # this bill only, not saved

    subtotal = tax = Decimal("0")
    item_rates = {}
    for pid, qty in wanted.items():
        p = products[pid]
        if cfg.stock_management_enabled and not cfg.allow_negative_stock:
            stock = Product.objects.with_stock(store=store).get(pk=pid).stock
            if qty > stock:
                raise SaleError(f"Not enough stock for {p.name}.")
        line = money(p.sell_price * qty)
        subtotal += line
        rate = (p.gst_rate if cfg.product_level_tax else cfg.default_gst_rate) if cfg.gst_enabled else Decimal("0")
        item_rates[pid] = rate
        if cfg.tax_calc_mode == "exclusive":
            tax += line * rate / Decimal("100")
        else:
            tax += line * rate / (Decimal("100") + rate)

    discount = money(data.get("discount") or 0)
    if discount > 0 and not cfg.enable_discounts:
        raise SaleError("Discounts are disabled for this store.")
    if discount > subtotal:
        raise SaleError("Discount is more than the bill.")
    if subtotal > 0 and cfg.max_discount_pct < Decimal("100"):
        max_disc = money(subtotal * cfg.max_discount_pct / Decimal("100"))
        if discount > max_disc:
            raise SaleError(f"Discount exceeds maximum allowed ({cfg.max_discount_pct}%).")

    taxable_after_disc = subtotal - discount
    tax = money(tax * taxable_after_disc / subtotal) if subtotal else money(0)
    total = taxable_after_disc + tax if cfg.tax_calc_mode == "exclusive" else taxable_after_disc

    payments = [(p["mode"], money(p["amount"])) for p in data.get("payments", [])]
    allowed_modes = set(cfg.enabled_payment_modes())
    if cfg.enable_customer_credit or cfg.pay_credit:
        allowed_modes.add("credit")
    if any(mode not in allowed_modes for mode, _ in payments):
        raise SaleError("Selected payment mode is not enabled for this store.")
    if len(payments) > 1 and not cfg.allow_split_payments:
        raise SaleError("Split payments are disabled for this store.")

    customer = None
    if data.get("customer"):
        customer = Customer.objects.select_for_update().filter(shop=shop, pk=data["customer"]).first()
        if not customer:
            raise SaleError("Customer not found.")
        if cfg.require_customer_phone and not (customer.phone or "").strip():
            raise SaleError("Customer phone number is required by store settings.")
    elif not cfg.enable_guest_checkout:
        raise SaleError("Guest checkout is disabled. Please select a customer.")

    # Loyalty points redemption
    redeem_req = int(data.get("redeem_points") or 0)
    redeemed_used = 0
    loyalty_discount = Decimal("0.00")
    if redeem_req < 0:
        raise SaleError("Redeem points cannot be negative.")
    if redeem_req > 0:
        if not cfg.enable_loyalty_points:
            raise SaleError("Loyalty points are disabled for this store.")
        if not customer:
            raise SaleError("Select a customer to redeem loyalty points.")
        if redeem_req > customer.loyalty_points:
            raise SaleError(f"{customer.name} only has {customer.loyalty_points} loyalty points.")
        pt_val = cfg.loyalty_point_value or Decimal("1.00")
        raw_val = (Decimal(redeem_req) * pt_val).quantize(Decimal("0.01"))
        loyalty_discount = min(total, raw_val)
        if pt_val > 0 and loyalty_discount > 0:
            redeemed_used = min(redeem_req, int((loyalty_discount / pt_val).quantize(Decimal("1"), rounding=ROUND_HALF_UP)))

    payable_total = max(Decimal("0.00"), total - loyalty_discount)

    non_credit = [(m, a) for m, a in payments if m != "credit"]
    explicit_credit = sum((a for m, a in payments if m == "credit"), Decimal("0.00"))
    settled_tendered = sum((amount for _, amount in non_credit), Decimal("0.00"))
    change = max(Decimal("0.00"), settled_tendered - payable_total)
    cash_tendered = sum((amount for mode, amount in non_credit if mode == "cash"), Decimal("0.00"))
    if change > cash_tendered:
        raise SaleError("Only cash payments can exceed the bill total.")

    paid_settled = min(payable_total, settled_tendered)
    credit_due = max(Decimal("0.00"), payable_total - paid_settled)
    if credit_due > Decimal("0.00"):
        credit_enabled = cfg.enable_customer_credit or cfg.pay_credit or cfg.allow_partial_payments
        if explicit_credit > Decimal("0.00") and not (cfg.enable_customer_credit or cfg.pay_credit):
            raise SaleError("Customer credit (Pay Later) is disabled for this store.")
        if not credit_enabled:
            raise SaleError(f"Payments must add up to {payable_total}.")
        if not customer:
            raise SaleError("Please select a customer for credit or partial payment.")
        if cfg.enable_customer_credit_limit and customer.credit_limit is not None:
            if customer.credit_balance + credit_due > customer.credit_limit:
                raise SaleError(
                    f"Credit limit exceeded for {customer.name} "
                    f"(Limit: ₹{customer.credit_limit}, Current Due: ₹{customer.credit_balance}, Added: ₹{credit_due})."
                )

    if seq.last_no == 0 and cfg.invoice_starting_no > 1 and not Sale.objects.filter(shop=shop, store=store).exists():
        seq.last_no = cfg.invoice_starting_no - 1
    seq.last_no += 1
    seq.save()
    prefix = (cfg.invoice_prefix or "INV").strip() or "INV"
    store_code = (store.code or f"S{store.pk}").upper()
    invoice_no = cfg.invoice_format.format(
        prefix=prefix,
        fy=year,
        store=store_code,
        num=f"{seq.last_no:04d}",
    )[:20]

    earned_points = 0
    if cfg.enable_loyalty_points and customer and payable_total > Decimal("0.00") and cfg.loyalty_earn_per_100 > 0:
        earned_points = int((payable_total // Decimal("100")) * cfg.loyalty_earn_per_100)

    sale = Sale.objects.create(
        shop=shop, store=store, shift=active_shift, user=user, customer=customer, key=data["key"],
        invoice_no=invoice_no,
        subtotal=subtotal, discount=discount, tax=tax, total=payable_total,
        paid_amount=paid_settled, due_amount=credit_due,
        loyalty_points_earned=earned_points, loyalty_points_redeemed=redeemed_used,
        loyalty_discount=loyalty_discount)

    for pid, qty in wanted.items():
        p = products[pid]
        SaleItem.objects.create(sale=sale, product=p, qty=qty,
                                price=p.sell_price, gst_rate=item_rates[pid])
        StockMovement.objects.create(shop=shop, store=store, product=p, qty=-qty,
                                     kind="sale", note=sale.invoice_no)
    remaining_change = change
    for idx, (mode, amount) in enumerate(non_credit):
        recorded = amount
        if mode == "cash" and remaining_change > 0:
            deduct = min(recorded, remaining_change)
            recorded -= deduct
            remaining_change -= deduct
        if recorded > 0 or (payable_total == 0 and credit_due == 0 and idx == 0):
            Payment.objects.create(sale=sale, mode=mode, amount=recorded)

    if customer and (credit_due > Decimal("0.00") or redeemed_used > 0 or earned_points > 0):
        from apps.parties.models import CustomerCreditLedger, LoyaltyTransaction
        if credit_due > Decimal("0.00"):
            customer.credit_balance = (customer.credit_balance + credit_due).quantize(Decimal("0.01"))
            CustomerCreditLedger.objects.create(
                shop=shop, store=store, customer=customer, sale=sale,
                entry_type=CustomerCreditLedger.EntryType.CREDIT_SALE,
                delta=credit_due, balance_after=customer.credit_balance,
                reference_no=sale.invoice_no, note=f"Credit due on {sale.invoice_no}",
                created_by=user,
            )
        if redeemed_used > 0:
            customer.loyalty_points = max(0, customer.loyalty_points - redeemed_used)
            LoyaltyTransaction.objects.create(
                shop=shop, customer=customer, sale=sale,
                points_delta=-redeemed_used, balance_after=customer.loyalty_points,
                amount_value=loyalty_discount, note=f"Redeemed on {sale.invoice_no}",
                created_by=user,
            )
        if earned_points > 0:
            customer.loyalty_points += earned_points
            LoyaltyTransaction.objects.create(
                shop=shop, customer=customer, sale=sale,
                points_delta=earned_points, balance_after=customer.loyalty_points,
                note=f"Earned on {sale.invoice_no}",
                created_by=user,
            )
        customer.save(update_fields=["credit_balance", "loyalty_points"])

    sale._received = settled_tendered
    sale._change = change
    return sale


@transaction.atomic
def void_sale(shop, pk, user=None):
    sale = Sale.objects.select_for_update().get(shop=shop, pk=pk)
    if sale.is_void:
        return
    store = sale.store or Store.for_shop(shop)
    if not StoreSettings.for_store(store).allow_sale_cancellation:
        raise SaleError("Sale cancellation is disabled in Store Settings.")
    for item in sale.items.all():
        StockMovement.objects.create(shop=shop, store=store, product=item.product, qty=item.qty,
                                     kind="sale", note=f"Void {sale.invoice_no}")
    cash_paid = sum((p.amount for p in sale.payments.filter(mode="cash")), Decimal("0.00"))
    if cash_paid > Decimal("0.00"):
        from apps.cash.models import CashMovement, CashShift
        from apps.cash.services import active_shift_for_checkout, record_movement
        target_shift = None
        if sale.shift_id and sale.shift.status == CashShift.Status.OPEN:
            target_shift = sale.shift
        else:
            target_shift = active_shift_for_checkout(shop, store, user or sale.user)
        if target_shift is not None:
            record_movement(
                shop,
                target_shift,
                user or sale.user,
                movement_type=CashMovement.MovementType.CASH_REFUND,
                amount=cash_paid,
                reason=f"Void refund for {sale.invoice_no}",
                reference_sale=sale,
            )

    if sale.customer_id and (sale.due_amount > Decimal("0.00") or sale.loyalty_points_earned or sale.loyalty_points_redeemed):
        from apps.parties.models import CustomerCreditLedger, LoyaltyTransaction
        cust = Customer.objects.select_for_update().get(pk=sale.customer_id)
        if sale.due_amount > Decimal("0.00"):
            rev_amt = sale.due_amount
            cust.credit_balance = max(Decimal("0.00"), (cust.credit_balance - rev_amt).quantize(Decimal("0.01")))
            CustomerCreditLedger.objects.create(
                shop=shop, store=store, customer=cust, sale=sale,
                entry_type=CustomerCreditLedger.EntryType.VOID_REVERSAL,
                delta=-rev_amt, balance_after=cust.credit_balance,
                reference_no=f"VOID-{sale.invoice_no}"[:32],
                note=f"Reversed due for voided bill {sale.invoice_no}",
                created_by=user,
            )
            sale.due_amount = Decimal("0.00")
        net_pts = sale.loyalty_points_redeemed - sale.loyalty_points_earned
        if net_pts != 0:
            cust.loyalty_points = max(0, cust.loyalty_points + net_pts)
            LoyaltyTransaction.objects.create(
                shop=shop, customer=cust, sale=sale,
                points_delta=net_pts, balance_after=cust.loyalty_points,
                note=f"Void adjustment for {sale.invoice_no}",
                created_by=user,
            )
        cust.save(update_fields=["credit_balance", "loyalty_points"])

    sale.is_void = True
    sale.save(update_fields=["is_void", "due_amount"])