from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from uuid import UUID

from django.db import transaction
from django.utils import timezone

from apps.accounts.models import User
from apps.cash.models import CashMovement
from apps.cash.services import CashError, active_shift_for_checkout, record_movement
from apps.catalog.models import Product, StockMovement
from apps.parties.models import Supplier, SupplierLedger
from apps.settings_app.models import StoreSettings
from apps.tenants.models import Store
from .models import (
    Purchase,
    PurchaseAuditLog,
    PurchaseItem,
    PurchasePayment,
    PurchaseReturn,
    PurchaseReturnItem,
    ZERO,
)


class PurchaseError(Exception):
    """Domain validation error for purchases, payables, and purchase returns."""


def money(value, *, allow_zero=True) -> Decimal:
    try:
        dec = Decimal(str(value if value not in (None, "") else "0")).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise PurchaseError("Invalid monetary amount.") from exc
    if dec < ZERO or (not allow_zero and dec == ZERO):
        raise PurchaseError("Amount must be positive." if not allow_zero else "Amount cannot be negative.")
    return dec


def qty_dec(value, *, allow_zero=False) -> Decimal:
    try:
        dec = Decimal(str(value if value not in (None, "") else "0")).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise PurchaseError("Invalid quantity.") from exc
    if dec < ZERO or (not allow_zero and dec == ZERO):
        raise PurchaseError("Quantity must be greater than zero.")
    return dec


def _next_bill_no(shop) -> str:
    n = Purchase.objects.filter(shop=shop).count() + 1
    while True:
        candidate = f"PB-{n:05d}"
        if not Purchase.objects.filter(shop=shop, bill_no=candidate).exists():
            return candidate
        n += 1


def _next_payment_no(shop) -> str:
    n = PurchasePayment.objects.filter(shop=shop).count() + 1
    while True:
        candidate = f"SPAY-{n:05d}"
        if not PurchasePayment.objects.filter(shop=shop, payment_no=candidate).exists():
            return candidate
        n += 1


def _next_return_no(shop) -> str:
    n = PurchaseReturn.objects.filter(shop=shop).count() + 1
    while True:
        candidate = f"PRET-{n:05d}"
        if not PurchaseReturn.objects.filter(shop=shop, return_no=candidate).exists():
            return candidate
        n += 1


def _next_adj_no(shop) -> str:
    n = SupplierLedger.objects.filter(
        shop=shop,
        entry_type__in=[SupplierLedger.EntryType.DEBIT_ADJ, SupplierLedger.EntryType.CREDIT_ADJ],
    ).count() + 1
    return f"SADJ-{n:05d}"


def _record_supplier_ledger(
    shop,
    supplier: Supplier,
    *,
    entry_type: str,
    debit: Decimal = ZERO,
    credit: Decimal = ZERO,
    payment_mode: str = "",
    reference_no: str = "",
    note: str = "",
    purchase=None,
    purchase_return=None,
    store=None,
    actor=None,
) -> SupplierLedger:
    net_balance = (supplier.payable_balance - supplier.credit_balance).quantize(Decimal("0.01"))
    return SupplierLedger.objects.create(
        shop=shop,
        supplier=supplier,
        store=store,
        purchase=purchase,
        purchase_return=purchase_return,
        entry_type=entry_type,
        debit=debit,
        credit=credit,
        balance_after=net_balance,
        payment_mode=payment_mode,
        reference_no=reference_no[:48],
        note=note,
        created_by=actor,
    )


@transaction.atomic
def initialize_supplier_opening(supplier: Supplier, actor=None) -> Supplier:
    opening = money(supplier.opening_balance or ZERO)
    if opening <= ZERO:
        return supplier
    locked = Supplier.objects.select_for_update().get(pk=supplier.pk)
    if SupplierLedger.objects.filter(
        shop=locked.shop, supplier=locked, entry_type=SupplierLedger.EntryType.OPENING
    ).exists():
        return locked
    locked.payable_balance = (locked.payable_balance + opening).quantize(Decimal("0.01"))
    locked.save(update_fields=["payable_balance"])
    _record_supplier_ledger(
        locked.shop,
        locked,
        entry_type=SupplierLedger.EntryType.OPENING,
        credit=opening,
        reference_no=locked.code or f"SUP-{locked.pk}",
        note="Opening payable balance at supplier setup",
        store=locked.store,
        actor=actor,
    )
    return locked


def _snapshot_purchase(purchase: Purchase) -> dict:
    return {
        "supplier_id": purchase.supplier_id,
        "bill_no": purchase.bill_no,
        "date": str(purchase.date),
        "due_date": str(purchase.due_date) if purchase.due_date else "",
        "status": purchase.status,
        "subtotal": str(purchase.subtotal),
        "discount": str(purchase.discount),
        "tax_amount": str(purchase.tax_amount),
        "additional_charges": str(purchase.additional_charges),
        "total": str(purchase.total),
        "items": [
            {
                "product_id": it.product_id,
                "qty": str(it.qty),
                "cost_price": str(it.cost_price),
                "discount": str(it.discount),
                "gst_rate": str(it.gst_rate),
                "gst_amount": str(it.gst_amount),
                "line_total": str(it.line_total),
            }
            for it in purchase.items.order_by("id")
        ],
    }


def _can_edit_posted_purchase(actor: User) -> bool:
    return actor.role in (User.Role.OWNER, User.Role.ADMIN) or actor.has_module_perm("purchase_edit")


def _can_approve_purchase_mod(actor: User) -> bool:
    return actor.role in (User.Role.OWNER, User.Role.ADMIN) or actor.has_module_perm("purchase_approve")


@transaction.atomic
def create_or_update_purchase(
    shop,
    store: Store,
    actor: User,
    *,
    supplier: Supplier,
    bill_no: str = "",
    date=None,
    due_date=None,
    status: str = Purchase.Status.POSTED,
    discount=ZERO,
    additional_charges=ZERO,
    notes: str = "",
    items_data: list | None = None,
    purchase: Purchase | None = None,
    edit_reason: str = "",
    supplier_gstin: str = "",
    place_of_supply_code: str = "",
    is_reverse_charge: bool = False,
    itc_status: str = Purchase.ITCStatus.UNVERIFIED,
) -> Purchase:
    if supplier.shop_id != shop.id:
        raise PurchaseError("Selected supplier does not belong to this business.")
    if status not in (Purchase.Status.DRAFT, Purchase.Status.POSTED):
        raise PurchaseError("Invalid purchase status.")
    if not items_data:
        raise PurchaseError("Add at least one product item to the purchase.")

    parsed_items = []
    prod_ids = []
    for row in items_data:
        prod = row.get("product")
        pid = prod.pk if isinstance(prod, Product) else int(prod)
        qty = qty_dec(row.get("qty"))
        cost_price = money(row.get("cost_price"))
        item_disc = money(row.get("discount", ZERO))
        gst_rate = money(row.get("gst_rate", ZERO))
        cess_rate = money(row.get("cess_rate", ZERO))
        hsn_code = (row.get("hsn_code") or "").strip()
        if gst_rate > Decimal("100.00"):
            raise PurchaseError("GST rate cannot exceed 100%.")
        prod_ids.append(pid)
        parsed_items.append({
            "product_id": pid,
            "qty": qty,
            "cost_price": cost_price,
            "discount": item_disc,
            "gst_rate": gst_rate,
            "cess_rate": cess_rate,
            "hsn_code": hsn_code,
        })

    products = {
        p.pk: p for p in Product.objects.filter(shop=shop, pk__in=set(prod_ids))
    }
    if len(products) != len(set(prod_ids)):
        raise PurchaseError("One or more products were not found in your catalog.")

    from apps.gst.services import GSTCalculationService
    effective_sup_gstin = (supplier_gstin or supplier.tax_number or "").strip().upper()
    supply_ctx = GSTCalculationService.resolve_supply_context(
        store,
        StoreSettings.for_store(store),
        supplier=supplier,
        party_gstin=effective_sup_gstin,
        explicit_pos_code=place_of_supply_code,
    )
    supply_type = supply_ctx["supply_type"]

    # Recalculate every line and bill total server-side.
    subtotal = ZERO
    tax_amount = ZERO
    cgst_sum = sgst_sum = igst_sum = utgst_sum = cess_sum = ZERO
    computed_lines = []
    new_qty_by_prod = {}
    for row in parsed_items:
        prod = products[row["product_id"]]
        line_gross = (row["qty"] * row["cost_price"]).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if row["discount"] > line_gross:
            raise PurchaseError(f"Item discount cannot exceed line amount for {prod.name}.")
        net_base = (line_gross - row["discount"]).quantize(Decimal("0.01"))
        gst_amt = (net_base * row["gst_rate"] / Decimal("100")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        cess_amt = (net_base * row["cess_rate"] / Decimal("100")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if supply_type == "inter":
            cgst_l = sgst_l = utgst_l = ZERO
            igst_l = gst_amt
        elif supply_type == "ut":
            cgst_l = (gst_amt / Decimal("2")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            utgst_l = (gst_amt - cgst_l).quantize(Decimal("0.01"))
            sgst_l = igst_l = ZERO
        else:
            cgst_l = (gst_amt / Decimal("2")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            sgst_l = (gst_amt - cgst_l).quantize(Decimal("0.01"))
            igst_l = utgst_l = ZERO
        total_line_tax = (gst_amt + cess_amt).quantize(Decimal("0.01"))
        line_total = (net_base + total_line_tax).quantize(Decimal("0.01"))
        subtotal += net_base
        tax_amount += total_line_tax
        cgst_sum += cgst_l
        sgst_sum += sgst_l
        igst_sum += igst_l
        utgst_sum += utgst_l
        cess_sum += cess_amt
        new_qty_by_prod[prod.pk] = new_qty_by_prod.get(prod.pk, ZERO) + row["qty"]
        computed_lines.append({
            "product": prod,
            "hsn_code": row["hsn_code"] or prod.hsn_code or "",
            "qty": row["qty"],
            "cost_price": row["cost_price"],
            "discount": row["discount"],
            "gst_rate": row["gst_rate"],
            "cess_rate": row["cess_rate"],
            "cgst_amount": cgst_l,
            "sgst_amount": sgst_l,
            "igst_amount": igst_l,
            "utgst_amount": utgst_l,
            "cess_amount": cess_amt,
            "gst_amount": total_line_tax,
            "line_total": line_total,
        })

    bill_discount = money(discount)
    if bill_discount > (subtotal + tax_amount):
        raise PurchaseError("Bill discount cannot exceed subtotal + GST.")
    add_charges = money(additional_charges)
    new_total = max(ZERO, (subtotal + tax_amount - bill_discount + add_charges).quantize(Decimal("0.01")))
    clean_bill_no = (bill_no or "").strip() or _next_bill_no(shop)
    clean_date = date or timezone.localdate()
    clean_reason = (edit_reason or "").strip()

    is_edit = purchase is not None and purchase.pk is not None
    was_posted = False
    old_total = ZERO
    old_supplier_id = supplier.pk
    old_qty_by_prod = {}
    before_snap = {}

    if is_edit:
        purchase = Purchase.objects.select_for_update().get(shop=shop, pk=purchase.pk)
        if purchase.is_locked:
            raise PurchaseError("This purchase is in a locked accounting period and cannot be edited.")
        was_posted = purchase.status == Purchase.Status.POSTED
        before_snap = _snapshot_purchase(purchase)
        old_total = purchase.total
        old_supplier_id = purchase.supplier_id
        if was_posted:
            if not _can_edit_posted_purchase(actor):
                raise PurchaseError("You do not have permission to edit posted purchases.")
            if status == Purchase.Status.DRAFT:
                raise PurchaseError("A posted purchase cannot be reverted to Draft.")
            if (purchase.paid_amount > ZERO or purchase.credit_applied > ZERO) and not _can_approve_purchase_mod(actor):
                raise PurchaseError("Modifying an already-paid purchase requires Approve Purchase Modifications permission.")
            if not clean_reason:
                raise PurchaseError("A reason is required when modifying a posted purchase.")
            if supplier.pk != old_supplier_id and (
                purchase.paid_amount > ZERO or purchase.credit_applied > ZERO or purchase.returned_amount > ZERO
            ):
                raise PurchaseError("Cannot change supplier on a bill that already has payments or returns.")
            if new_total < purchase.effective_settled:
                raise PurchaseError(
                    f"New total (₹{new_total}) cannot be less than already settled amount (₹{purchase.effective_settled})."
                )
            for existing_it in purchase.items.all():
                old_qty_by_prod[existing_it.product_id] = old_qty_by_prod.get(existing_it.product_id, ZERO) + existing_it.qty
                if existing_it.returned_qty > ZERO:
                    new_for_pid = new_qty_by_prod.get(existing_it.product_id, ZERO)
                    if new_for_pid < existing_it.returned_qty:
                        raise PurchaseError(
                            f"Cannot reduce {existing_it.product.name} below returned quantity ({existing_it.returned_qty})."
                        )
    else:
        purchase = Purchase(shop=shop, store=store, created_by=actor)

    effective_store = purchase.store or store
    cfg = StoreSettings.for_store(effective_store)

    # Preserve returned_qty mapped by product if editing posted purchase with prior returns.
    existing_returns_map = {}
    if is_edit:
        for old_it in purchase.items.all():
            if old_it.returned_qty > ZERO:
                existing_returns_map[old_it.product_id] = existing_returns_map.get(old_it.product_id, ZERO) + old_it.returned_qty
        purchase.items.all().delete()

    purchase.supplier = supplier
    purchase.supplier_gstin = effective_sup_gstin
    purchase.place_of_supply_code = supply_ctx["place_of_supply_code"]
    purchase.supply_type = supply_type
    purchase.is_reverse_charge = bool(is_reverse_charge)
    if not is_edit or itc_status:
        if itc_status in {c[0] for c in Purchase.ITCStatus.choices}:
            purchase.itc_status = itc_status
    purchase.bill_no = clean_bill_no
    purchase.date = clean_date
    purchase.due_date = due_date
    purchase.status = status
    purchase.subtotal = subtotal
    purchase.discount = bill_discount
    purchase.cgst_amount = cgst_sum
    purchase.sgst_amount = sgst_sum
    purchase.igst_amount = igst_sum
    purchase.utgst_amount = utgst_sum
    purchase.cess_amount = cess_sum
    purchase.tax_amount = tax_amount
    purchase.additional_charges = add_charges
    purchase.total = new_total
    purchase.notes = (notes or "").strip()
    if status == Purchase.Status.POSTED and not purchase.posted_at:
        purchase.posted_at = timezone.now()
    purchase.save()

    for line in computed_lines:
        pid = line["product"].pk
        ret_qty = existing_returns_map.pop(pid, ZERO)
        PurchaseItem.objects.create(
            purchase=purchase,
            product=line["product"],
            hsn_code=line["hsn_code"],
            qty=line["qty"],
            cost_price=line["cost_price"],
            discount=line["discount"],
            gst_rate=line["gst_rate"],
            cess_rate=line["cess_rate"],
            cgst_amount=line["cgst_amount"],
            sgst_amount=line["sgst_amount"],
            igst_amount=line["igst_amount"],
            utgst_amount=line["utgst_amount"],
            cess_amount=line["cess_amount"],
            gst_amount=line["gst_amount"],
            line_total=line["line_total"],
            returned_qty=ret_qty,
        )
        if status == Purchase.Status.POSTED and line["cost_price"] > ZERO:
            Product.objects.filter(pk=pid).update(cost_price=line["cost_price"])

    # Inventory & Supplier Ledger sync
    if status == Purchase.Status.POSTED:
        if not was_posted:
            # Brand new posted purchase or Draft -> Posted conversion
            for pid, qty in new_qty_by_prod.items():
                StockMovement.objects.create(
                    shop=shop,
                    store=effective_store,
                    product=products[pid],
                    qty=qty,
                    kind=StockMovement.Kind.PURCHASE,
                    note=f"Purchase {purchase.bill_no}",
                )
            locked_sup = Supplier.objects.select_for_update().get(shop=shop, pk=supplier.pk)
            locked_sup.payable_balance = (locked_sup.payable_balance + new_total).quantize(Decimal("0.01"))
            locked_sup.save(update_fields=["payable_balance"])
            _record_supplier_ledger(
                shop,
                locked_sup,
                entry_type=SupplierLedger.EntryType.PURCHASE,
                credit=new_total,
                reference_no=purchase.bill_no,
                note=f"Purchase bill {purchase.bill_no}",
                purchase=purchase,
                store=effective_store,
                actor=actor,
            )
        else:
            # Posted purchase edit: append delta StockMovements, NEVER overwrite history.
            for pid in set(old_qty_by_prod) | set(new_qty_by_prod):
                delta_qty = new_qty_by_prod.get(pid, ZERO) - old_qty_by_prod.get(pid, ZERO)
                if delta_qty == ZERO:
                    continue
                prod = products.get(pid) or Product.objects.get(shop=shop, pk=pid)
                if delta_qty < ZERO and not cfg.allow_negative_stock:
                    avail = prod.stock_for_store(effective_store)
                    if avail + delta_qty < ZERO:
                        raise PurchaseError(
                            f"Cannot reduce {prod.name} by {-delta_qty}; only {avail} remaining in stock."
                        )
                StockMovement.objects.create(
                    shop=shop,
                    store=effective_store,
                    product=prod,
                    qty=delta_qty,
                    kind=StockMovement.Kind.ADJUSTMENT,
                    note=f"Purchase edit {purchase.bill_no}: {clean_reason[:80]}",
                )

            if supplier.pk == old_supplier_id:
                delta_total = (new_total - old_total).quantize(Decimal("0.01"))
                if delta_total != ZERO:
                    locked_sup = Supplier.objects.select_for_update().get(shop=shop, pk=supplier.pk)
                    if delta_total > ZERO:
                        locked_sup.payable_balance = (locked_sup.payable_balance + delta_total).quantize(Decimal("0.01"))
                        locked_sup.save(update_fields=["payable_balance"])
                        _record_supplier_ledger(
                            shop,
                            locked_sup,
                            entry_type=SupplierLedger.EntryType.PURCHASE_EDIT,
                            credit=delta_total,
                            reference_no=purchase.bill_no,
                            note=f"Bill edit (+): {clean_reason}",
                            purchase=purchase,
                            store=effective_store,
                            actor=actor,
                        )
                    else:
                        reduce_amt = -delta_total
                        locked_sup.payable_balance = max(ZERO, (locked_sup.payable_balance - reduce_amt).quantize(Decimal("0.01")))
                        locked_sup.save(update_fields=["payable_balance"])
                        _record_supplier_ledger(
                            shop,
                            locked_sup,
                            entry_type=SupplierLedger.EntryType.PURCHASE_EDIT,
                            debit=reduce_amt,
                            reference_no=purchase.bill_no,
                            note=f"Bill edit (-): {clean_reason}",
                            purchase=purchase,
                            store=effective_store,
                            actor=actor,
                        )
            else:
                old_sup = Supplier.objects.select_for_update().get(shop=shop, pk=old_supplier_id)
                old_sup.payable_balance = max(ZERO, (old_sup.payable_balance - old_total).quantize(Decimal("0.01")))
                old_sup.save(update_fields=["payable_balance"])
                _record_supplier_ledger(
                    shop,
                    old_sup,
                    entry_type=SupplierLedger.EntryType.PURCHASE_EDIT,
                    debit=old_total,
                    reference_no=purchase.bill_no,
                    note=f"Reassigned bill out: {clean_reason}",
                    purchase=purchase,
                    store=effective_store,
                    actor=actor,
                )
                new_sup = Supplier.objects.select_for_update().get(shop=shop, pk=supplier.pk)
                new_sup.payable_balance = (new_sup.payable_balance + new_total).quantize(Decimal("0.01"))
                new_sup.save(update_fields=["payable_balance"])
                _record_supplier_ledger(
                    shop,
                    new_sup,
                    entry_type=SupplierLedger.EntryType.PURCHASE,
                    credit=new_total,
                    reference_no=purchase.bill_no,
                    note=f"Reassigned bill in: {clean_reason}",
                    purchase=purchase,
                    store=effective_store,
                    actor=actor,
                )

    after_snap = _snapshot_purchase(purchase)
    action_label = "created" if not is_edit else ("posted_from_draft" if not was_posted and status == Purchase.Status.POSTED else ("edited_posted" if was_posted else "edited_draft"))
    PurchaseAuditLog.objects.create(
        shop=shop,
        purchase=purchase,
        user=actor,
        action=action_label,
        before_data=before_snap,
        after_data=after_snap,
        reason=clean_reason or f"Purchase {action_label}",
    )
    return purchase


@transaction.atomic
def record_supplier_payment(
    shop,
    store: Store,
    actor: User,
    *,
    supplier: Supplier,
    purchase: Purchase | None = None,
    amount=ZERO,
    apply_credit=ZERO,
    payment_mode: str = PurchasePayment.Mode.CASH,
    payment_date=None,
    reference_no: str = "",
    notes: str = "",
    idempotency_key=None,
) -> PurchasePayment:
    parsed_key = None
    if idempotency_key:
        try:
            parsed_key = UUID(str(idempotency_key))
        except (ValueError, TypeError):
            parsed_key = None
    if parsed_key:
        existing = PurchasePayment.objects.filter(shop=shop, idempotency_key=parsed_key).first()
        if existing:
            return existing

    valid_modes = {c[0] for c in PurchasePayment.Mode.choices}
    if payment_mode not in valid_modes:
        raise PurchaseError("Invalid payment method.")

    pay_amt = money(amount)
    credit_amt = money(apply_credit)
    total_settling = (pay_amt + credit_amt).quantize(Decimal("0.01"))
    if total_settling <= ZERO:
        raise PurchaseError("Enter a payment amount or supplier credit to apply.")

    locked_sup = Supplier.objects.select_for_update().get(shop=shop, pk=supplier.pk)
    if credit_amt > locked_sup.credit_balance:
        raise PurchaseError(f"Applied credit (₹{credit_amt}) exceeds available supplier credit (₹{locked_sup.credit_balance}).")

    locked_bill = None
    if purchase is not None:
        locked_bill = Purchase.objects.select_for_update().get(shop=shop, pk=purchase.pk)
        if locked_bill.supplier_id != locked_sup.pk:
            raise PurchaseError("Purchase bill does not belong to the selected supplier.")
        if locked_bill.status != Purchase.Status.POSTED:
            raise PurchaseError("Cannot record payments against a Draft purchase.")
        out = locked_bill.outstanding_amount
        if out <= ZERO:
            raise PurchaseError("This purchase bill is already fully settled.")
        if total_settling > out:
            raise PurchaseError(f"Settlement (₹{total_settling}) exceeds bill outstanding balance (₹{out}).")
        locked_bill.paid_amount = (locked_bill.paid_amount + pay_amt).quantize(Decimal("0.01"))
        locked_bill.credit_applied = (locked_bill.credit_applied + credit_amt).quantize(Decimal("0.01"))
        locked_bill.save(update_fields=["paid_amount", "credit_applied"])
    else:
        if total_settling > locked_sup.payable_balance:
            raise PurchaseError(
                f"Settlement (₹{total_settling}) exceeds total supplier payable balance (₹{locked_sup.payable_balance})."
            )
        # FIFO allocate across open posted bills for this supplier
        rem_pay = pay_amt
        rem_cred = credit_amt
        open_bills = Purchase.objects.select_for_update().filter(
            shop=shop, supplier=locked_sup, status=Purchase.Status.POSTED
        ).order_by("date", "id")
        for bill in open_bills:
            out = bill.outstanding_amount
            if out <= ZERO:
                continue
            take_pay = min(out, rem_pay)
            out_after_pay = (out - take_pay).quantize(Decimal("0.01"))
            take_cred = min(out_after_pay, rem_cred)
            if take_pay > ZERO or take_cred > ZERO:
                bill.paid_amount = (bill.paid_amount + take_pay).quantize(Decimal("0.01"))
                bill.credit_applied = (bill.credit_applied + take_cred).quantize(Decimal("0.01"))
                bill.save(update_fields=["paid_amount", "credit_applied"])
                rem_pay = (rem_pay - take_pay).quantize(Decimal("0.01"))
                rem_cred = (rem_cred - take_cred).quantize(Decimal("0.01"))
            if rem_pay <= ZERO and rem_cred <= ZERO:
                break

    effective_store = (locked_bill.store if locked_bill and locked_bill.store_id else None) or store
    pay_no = _next_payment_no(shop)
    payment = PurchasePayment.objects.create(
        shop=shop,
        purchase=locked_bill,
        supplier=locked_sup,
        store=effective_store,
        payment_no=pay_no,
        amount=pay_amt,
        credit_used=credit_amt,
        payment_mode=payment_mode,
        payment_date=payment_date or timezone.localdate(),
        reference_no=(reference_no or "").strip(),
        notes=(notes or "").strip(),
        idempotency_key=parsed_key,
        created_by=actor,
    )

    locked_sup.payable_balance = max(ZERO, (locked_sup.payable_balance - total_settling).quantize(Decimal("0.01")))
    locked_sup.credit_balance = max(ZERO, (locked_sup.credit_balance - credit_amt).quantize(Decimal("0.01")))
    locked_sup.save(update_fields=["payable_balance", "credit_balance"])

    if pay_amt > ZERO:
        _record_supplier_ledger(
            shop,
            locked_sup,
            entry_type=SupplierLedger.EntryType.PAYMENT,
            debit=pay_amt,
            payment_mode=payment_mode,
            reference_no=pay_no,
            note=(notes or "").strip()
            or (f"Payment for {locked_bill.bill_no}" if locked_bill else "Supplier account payment"),
            purchase=locked_bill,
            store=effective_store,
            actor=actor,
        )

    # Record drawer cash payout when paying cash and an open cash shift exists
    if payment_mode == PurchasePayment.Mode.CASH and pay_amt > ZERO:
        shift = active_shift_for_checkout(shop, effective_store, actor)
        if shift is not None:
            cfg = StoreSettings.for_store(effective_store)
            if cfg.enable_cash_out:
                try:
                    record_movement(
                        shop,
                        shift,
                        actor,
                        movement_type=CashMovement.MovementType.CASH_PAID_OUT,
                        amount=pay_amt,
                        reason=f"Supplier payment {pay_no} ({locked_sup.name})",
                        notes=(notes or "").strip(),
                    )
                except CashError:
                    pass

    return payment


@transaction.atomic
def adjust_supplier_ledger(
    shop,
    store: Store,
    actor: User,
    *,
    supplier: Supplier,
    adj_type: str,
    amount,
    note: str,
    reference_no: str = "",
) -> SupplierLedger:
    amt = money(amount, allow_zero=False)
    clean_note = (note or "").strip()
    if not clean_note:
        raise PurchaseError("A reason/note is required for a ledger adjustment.")
    locked_sup = Supplier.objects.select_for_update().get(shop=shop, pk=supplier.pk)
    ref = (reference_no or "").strip() or _next_adj_no(shop)
    if adj_type == SupplierLedger.EntryType.CREDIT_ADJ:
        # Increases amount owed to supplier
        locked_sup.payable_balance = (locked_sup.payable_balance + amt).quantize(Decimal("0.01"))
        locked_sup.save(update_fields=["payable_balance"])
        return _record_supplier_ledger(
            shop,
            locked_sup,
            entry_type=SupplierLedger.EntryType.CREDIT_ADJ,
            credit=amt,
            reference_no=ref,
            note=clean_note,
            store=store,
            actor=actor,
        )
    elif adj_type == SupplierLedger.EntryType.DEBIT_ADJ:
        # Reduces payable first, excess becomes supplier credit
        reduce_p = min(amt, locked_sup.payable_balance)
        extra_c = (amt - reduce_p).quantize(Decimal("0.01"))
        locked_sup.payable_balance = (locked_sup.payable_balance - reduce_p).quantize(Decimal("0.01"))
        locked_sup.credit_balance = (locked_sup.credit_balance + extra_c).quantize(Decimal("0.01"))
        locked_sup.save(update_fields=["payable_balance", "credit_balance"])
        return _record_supplier_ledger(
            shop,
            locked_sup,
            entry_type=SupplierLedger.EntryType.DEBIT_ADJ,
            debit=amt,
            reference_no=ref,
            note=clean_note,
            store=store,
            actor=actor,
        )
    raise PurchaseError("Invalid adjustment type.")


def _can_approve_return(actor: User) -> bool:
    return actor.role in (User.Role.OWNER, User.Role.ADMIN) or actor.has_module_perm("purchase_return_approve")


@transaction.atomic
def create_purchase_return(
    shop,
    store: Store,
    actor: User,
    *,
    purchase: Purchase,
    reason: str = PurchaseReturn.Reason.DAMAGED,
    return_date=None,
    notes: str = "",
    items_data: list | None = None,
    auto_approve: bool = False,
) -> PurchaseReturn:
    locked_purchase = Purchase.objects.select_for_update().get(shop=shop, pk=purchase.pk)
    if locked_purchase.status != Purchase.Status.POSTED:
        raise PurchaseError("Purchase returns can only be created for Posted purchases.")
    if locked_purchase.is_locked:
        raise PurchaseError("This purchase is in a locked accounting period.")
    valid_reasons = {c[0] for c in PurchaseReturn.Reason.choices}
    if reason not in valid_reasons:
        raise PurchaseError("Invalid return reason.")
    if not items_data:
        raise PurchaseError("Select at least one product quantity to return.")

    p_items = {it.pk: it for it in locked_purchase.items.select_related("product")}
    subtotal = ZERO
    tax_amount = ZERO
    lines = []
    for row in items_data:
        item_id = int(row["purchase_item_id"])
        p_item = p_items.get(item_id)
        if not p_item:
            raise PurchaseError("Invalid purchase line item selected.")
        ret_qty = qty_dec(row.get("qty"))
        if ret_qty > p_item.returnable_qty:
            raise PurchaseError(
                f"Return qty ({ret_qty}) exceeds returnable qty ({p_item.returnable_qty}) for {p_item.product.name}."
            )
        unit_cost = p_item.effective_unit_cost
        line_base = (ret_qty * unit_cost).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        gst_amt = (line_base * p_item.gst_rate / Decimal("100")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        line_total = (line_base + gst_amt).quantize(Decimal("0.01"))
        subtotal += line_base
        tax_amount += gst_amt
        lines.append({
            "purchase_item": p_item,
            "product": p_item.product,
            "qty": ret_qty,
            "unit_cost": unit_cost,
            "gst_rate": p_item.gst_rate,
            "gst_amount": gst_amt,
            "line_total": line_total,
        })

    total = (subtotal + tax_amount).quantize(Decimal("0.01"))
    if total <= ZERO:
        raise PurchaseError("Return total must be greater than zero.")

    ret = PurchaseReturn.objects.create(
        shop=shop,
        purchase=locked_purchase,
        supplier=locked_purchase.supplier,
        store=locked_purchase.store or store,
        return_no=_next_return_no(shop),
        return_date=return_date or timezone.localdate(),
        reason=reason,
        status=PurchaseReturn.Status.PENDING,
        subtotal=subtotal,
        tax_amount=tax_amount,
        total=total,
        notes=(notes or "").strip(),
        created_by=actor,
    )
    for ln in lines:
        PurchaseReturnItem.objects.create(
            purchase_return=ret,
            purchase_item=ln["purchase_item"],
            product=ln["product"],
            qty=ln["qty"],
            unit_cost=ln["unit_cost"],
            gst_rate=ln["gst_rate"],
            gst_amount=ln["gst_amount"],
            line_total=ln["line_total"],
        )

    if auto_approve:
        if not _can_approve_return(actor):
            raise PurchaseError("You do not have permission to approve purchase returns.")
        ret = approve_purchase_return(shop, store, actor, return_id=ret.pk)

    return ret


@transaction.atomic
def approve_purchase_return(
    shop,
    store: Store,
    actor: User,
    *,
    return_id: int,
) -> PurchaseReturn:
    if not _can_approve_return(actor):
        raise PurchaseError("You do not have permission to approve purchase returns.")

    ret = PurchaseReturn.objects.select_for_update().get(shop=shop, pk=return_id)
    if ret.status == PurchaseReturn.Status.APPROVED:
        raise PurchaseError("This purchase return has already been approved.")

    purchase = Purchase.objects.select_for_update().get(shop=shop, pk=ret.purchase_id)
    if purchase.is_locked:
        raise PurchaseError("This purchase is in a locked accounting period.")
    supplier = Supplier.objects.select_for_update().get(shop=shop, pk=ret.supplier_id)
    effective_store = ret.store or purchase.store or store
    cfg = StoreSettings.for_store(effective_store)

    for r_item in ret.items.select_related("purchase_item", "product"):
        p_item = PurchaseItem.objects.select_for_update().get(pk=r_item.purchase_item_id)
        if r_item.qty > p_item.returnable_qty:
            raise PurchaseError(
                f"Cannot approve: {r_item.product.name} return qty ({r_item.qty}) exceeds remaining returnable qty ({p_item.returnable_qty})."
            )
        if not cfg.allow_negative_stock:
            avail = r_item.product.stock_for_store(effective_store)
            if avail < r_item.qty:
                raise PurchaseError(
                    f"Insufficient stock for {r_item.product.name} ({avail} available, {r_item.qty} to return)."
                )
        StockMovement.objects.create(
            shop=shop,
            store=effective_store,
            product=r_item.product,
            qty=-r_item.qty,
            kind=StockMovement.Kind.PURCHASE_RETURN,
            note=f"Purchase Return {ret.return_no} ({purchase.bill_no})",
        )
        p_item.returned_qty = (p_item.returned_qty + r_item.qty).quantize(Decimal("0.01"))
        p_item.save(update_fields=["returned_qty"])

    # Scenarios A (unpaid), B (partial), C (fully paid)
    bill_outstanding = purchase.outstanding_amount
    payable_reduced = min(ret.total, bill_outstanding)
    supplier_credit_added = max(ZERO, (ret.total - payable_reduced).quantize(Decimal("0.01")))

    if payable_reduced > ZERO:
        purchase.returned_amount = (purchase.returned_amount + payable_reduced).quantize(Decimal("0.01"))
        purchase.save(update_fields=["returned_amount"])
        supplier.payable_balance = max(ZERO, (supplier.payable_balance - payable_reduced).quantize(Decimal("0.01")))

    if supplier_credit_added > ZERO:
        supplier.credit_balance = (supplier.credit_balance + supplier_credit_added).quantize(Decimal("0.01"))

    supplier.save(update_fields=["payable_balance", "credit_balance"])

    ret.payable_reduced = payable_reduced
    ret.supplier_credit_added = supplier_credit_added
    ret.status = PurchaseReturn.Status.APPROVED
    ret.approved_by = actor
    ret.approved_at = timezone.now()
    ret.save(update_fields=["payable_reduced", "supplier_credit_added", "status", "approved_by", "approved_at"])

    _record_supplier_ledger(
        shop,
        supplier,
        entry_type=SupplierLedger.EntryType.PURCHASE_RETURN,
        debit=ret.total,
        reference_no=ret.return_no,
        note=f"Return ({ret.get_reason_display()}) against {purchase.bill_no}",
        purchase=purchase,
        purchase_return=ret,
        store=effective_store,
        actor=actor,
    )

    PurchaseAuditLog.objects.create(
        shop=shop,
        purchase=purchase,
        user=actor,
        action="purchase_return_approved",
        before_data={},
        after_data={
            "return_no": ret.return_no,
            "return_total": str(ret.total),
            "payable_reduced": str(payable_reduced),
            "supplier_credit_added": str(supplier_credit_added),
        },
        reason=f"{ret.get_reason_display()}: {ret.notes}".strip(": "),
    )
    from apps.gst.services import create_debit_note_for_purchase_return
    create_debit_note_for_purchase_return(ret, actor=actor)
    return ret
