from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from django.db import transaction
from django.utils import timezone

from apps.catalog.models import Product, StockMovement
from apps.gst.services import GSTCalculationService, GSTError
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
    line_discounts = {}
    for row in data["items"]:
        qty = money(row["qty"])
        if qty <= 0:
            raise SaleError("Quantity must be more than 0.")
        pid = int(row["product"])
        wanted[pid] = wanted.get(pid, 0) + qty
        if row.get("price") is not None:
            new_price[pid] = money(row["price"])
        if row.get("line_discount") is not None:
            line_discounts[pid] = (line_discounts.get(pid, Decimal("0.00")) + money(row["line_discount"])).quantize(Decimal("0.01"))
    if not wanted:
        raise SaleError("The bill is empty.")
    if cfg.require_opening_cash and active_shift is None:
        raise SaleError("Opening cash float is required. Please start a cash shift before billing.")

    products = {p.pk: p for p in Product.objects.select_for_update()
                .filter(shop=shop, is_deleted=False, is_active=True, pk__in=wanted).order_by("pk")}
    if len(products) != len(wanted):
        raise SaleError("Product not found.")

    for pid, price in new_price.items():
        if price != products[pid].sell_price:
            if user.role == "cashier":
                raise SaleError("Only a manager or owner can change prices.")
            products[pid].sell_price = price   # this bill only, not saved

    allow_out_of_stock = bool(data.get("allow_out_of_stock"))
    for pid, qty in wanted.items():
        p = products[pid]
        if cfg.stock_management_enabled and not cfg.allow_negative_stock and not allow_out_of_stock:
            stock = Product.objects.with_stock(store=store).get(pk=pid).stock
            if qty > stock:
                raise SaleError(f"Not enough stock for {p.name}.")

    discount = money(data.get("discount") or 0)
    pre_subtotal = sum((money(products[pid].sell_price * qty) for pid, qty in wanted.items()), Decimal("0.00"))
    total_line_disc = sum(line_discounts.values(), Decimal("0.00"))
    total_requested_disc = (discount + total_line_disc).quantize(Decimal("0.01"))
    if total_requested_disc > 0 and not cfg.enable_discounts:
        raise SaleError("Discounts are disabled for this store.")
    if total_requested_disc > pre_subtotal:
        raise SaleError("Discount is more than the bill.")
    if pre_subtotal > 0 and cfg.max_discount_pct < Decimal("100"):
        max_disc = money(pre_subtotal * cfg.max_discount_pct / Decimal("100"))
        if total_requested_disc > max_disc:
            raise SaleError(f"Discount exceeds maximum allowed ({cfg.max_discount_pct}%).")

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

    gst_items = [
        {
            "product": products[pid],
            "qty": qty,
            "unit_price": products[pid].sell_price,
            "line_discount": line_discounts.get(pid, Decimal("0.00")),
        }
        for pid, qty in wanted.items()
    ]
    try:
        gst_calc = GSTCalculationService.calculate_invoice(
            store=store,
            cfg=cfg,
            items=gst_items,
            invoice_discount=discount,
            customer=customer,
            explicit_pos_code=(data.get("place_of_supply_code") or "").strip(),
            is_reverse_charge=data.get("is_reverse_charge"),
        )
    except GSTError as exc:
        raise SaleError(str(exc)) from exc

    subtotal = gst_calc["gross_amount"]
    tax = gst_calc["total_tax"]
    total = gst_calc["final_amount"]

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
        subtotal=subtotal, discount=gst_calc["discount_amount"],
        taxable_amount=gst_calc["taxable_amount"],
        cgst_amount=gst_calc["cgst"],
        sgst_amount=gst_calc["sgst"],
        igst_amount=gst_calc["igst"],
        utgst_amount=gst_calc["utgst"],
        cess_amount=gst_calc["cess"],
        tax=tax,
        round_off=gst_calc["round_off"],
        total=payable_total,
        supply_type=gst_calc["supply_type"],
        place_of_supply=gst_calc["place_of_supply"],
        place_of_supply_code=gst_calc["place_of_supply_code"],
        invoice_type="b2b" if gst_calc["is_b2b"] else "b2c",
        is_reverse_charge=gst_calc["is_reverse_charge"],
        supplier_gstin_snapshot=gst_calc["supplier_gstin"],
        customer_gstin_snapshot=gst_calc["party_gstin"],
        paid_amount=paid_settled, due_amount=credit_due,
        loyalty_points_earned=earned_points, loyalty_points_redeemed=redeemed_used,
        loyalty_discount=loyalty_discount)

    for ln in gst_calc["lines"]:
        p = ln["product"]
        SaleItem.objects.create(
            sale=sale,
            product=p,
            hsn_code=ln["hsn_code"],
            unit=ln["unit"],
            tax_category=ln["tax_category"],
            qty=ln["qty"],
            price=ln["unit_price"],
            discount_amount=ln["discount_amount"],
            taxable_amount=ln["taxable_amount"],
            gst_rate=ln["gst_rate"],
            cgst_rate=ln["cgst_rate"],
            sgst_rate=ln["sgst_rate"],
            igst_rate=ln["igst_rate"],
            utgst_rate=ln["utgst_rate"],
            cess_rate=ln["cess_rate"],
            cgst_amount=ln["cgst_amount"],
            sgst_amount=ln["sgst_amount"],
            igst_amount=ln["igst_amount"],
            utgst_amount=ln["utgst_amount"],
            cess_amount=ln["cess_amount"],
            tax_amount=ln["tax_amount"],
        )
        StockMovement.objects.create(shop=shop, store=store, product=p, qty=-ln["qty"],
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