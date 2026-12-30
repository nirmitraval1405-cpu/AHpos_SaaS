from collections import defaultdict
from datetime import timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import secrets

from django.db import transaction
from django.db.models import F, Q, Sum
from django.db.models.functions import Coalesce
from django.utils import timezone

from apps.catalog.models import Product, StockMovement
from apps.parties.models import Customer, CustomerCreditLedger, Supplier
from apps.purchases.models import Purchase, PurchaseItem, PurchaseReturn
from apps.sales.models import InvoiceSequence, Sale, SaleItem
from apps.settings_app.models import StoreSettings
from apps.tenants.models import Store
from .indian_states import STATE_BY_CODE, resolve_state_code, validate_gstin
from .models import (
    CreditNote,
    DebitNote,
    GSTAuditLog,
    GSTRegistration,
    GSTTaxRate,
    HSNCode,
    ITCAdjustment,
    SalesReturn,
    SalesReturnItem,
    ZERO,
)

DECIMAL_2 = Decimal("0.01")


class GSTError(Exception):
    """Domain validation error for GST configuration, calculations, returns, and ITC."""


def money(value, *, allow_zero: bool = True) -> Decimal:
    try:
        dec = Decimal(str(value if value not in (None, "") else "0")).quantize(
            DECIMAL_2, rounding=ROUND_HALF_UP
        )
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise GSTError("Invalid monetary amount.") from exc
    if not dec.is_finite() or dec < ZERO or (not allow_zero and dec == ZERO):
        raise GSTError("Amount must be positive." if not allow_zero else "Amount cannot be negative.")
    return dec


def financial_year_for_date(on_date=None) -> str:
    d = on_date or timezone.localdate()
    start = d.year if d.month >= 4 else d.year - 1
    return f"{start % 100:02d}-{(start + 1) % 100:02d}"


def _int_to_indian_words(n: int) -> str:
    if n == 0:
        return "Zero"
    ones = [
        "", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine",
        "Ten", "Eleven", "Twelve", "Thirteen", "Fourteen", "Fifteen", "Sixteen",
        "Seventeen", "Eighteen", "Nineteen",
    ]
    tens = ["", "", "Twenty", "Thirty", "Forty", "Fifty", "Sixty", "Seventy", "Eighteen", "Ninety"]
    tens[8] = "Eighty"

    def two_digits(val: int) -> str:
        if val < 20:
            return ones[val]
        return f"{tens[val // 10]} {ones[val % 10]}".strip()

    parts = []
    crore, rem = divmod(n, 10_000_000)
    lakh, rem = divmod(rem, 100_000)
    thousand, rem = divmod(rem, 1_000)
    hundred, rem = divmod(rem, 100)
    if crore:
        parts.append(f"{_int_to_indian_words(crore)} Crore")
    if lakh:
        parts.append(f"{two_digits(lakh)} Lakh")
    if thousand:
        parts.append(f"{two_digits(thousand)} Thousand")
    if hundred:
        parts.append(f"{ones[hundred]} Hundred")
    if rem:
        parts.append(two_digits(rem))
    return " ".join(p for p in parts if p).strip()


def amount_in_words_inr(amount: Decimal) -> str:
    val = money(amount)
    rupees = int(val)
    paise = int(((val - Decimal(rupees)) * 100).quantize(Decimal("1")))
    text = f"Rupees {_int_to_indian_words(rupees)}"
    if paise:
        text += f" and {_int_to_indian_words(paise)} Paise"
    return f"{text} Only"


class GSTCalculationService:
    """Centralized Decimal-only Indian GST calculation engine."""

    @staticmethod
    def resolve_supply_context(
        store: Store,
        cfg: StoreSettings,
        *,
        customer=None,
        supplier=None,
        party_gstin: str = "",
        explicit_pos_code: str = "",
    ) -> dict:
        shop = store.shop
        reg = GSTRegistration.objects.filter(shop=shop, store=store, is_active=True).order_by("-is_default", "id").first()
        if reg is None:
            reg = GSTRegistration.objects.filter(shop=shop, store__isnull=True, is_active=True).order_by("-is_default", "id").first()

        supplier_gstin = (
            (reg.gstin if reg and reg.gstin else "")
            or (store.gst_no if store else "")
            or (shop.gst_no if shop else "")
        ).strip().upper()
        sup_state_code, sup_state_name = resolve_state_code(
            state_code=(reg.state_code if reg else "") or (cfg.state_code if cfg else ""),
            state_name=(reg.state_name if reg else "") or (store.state if store else ""),
            gstin=supplier_gstin,
        )

        cust_gstin = (party_gstin or (customer.tax_number if customer else "") or (supplier.tax_number if supplier else "")).strip().upper()
        party = customer or supplier
        pos_code, pos_name = resolve_state_code(
            state_code=explicit_pos_code or (getattr(party, "state_code", "") if party else ""),
            state_name=getattr(party, "state", "") if party else "",
            gstin=cust_gstin,
        )
        if not pos_code:
            fallback_pos = (
                (reg.default_place_of_supply if reg else "")
                or (cfg.default_place_of_supply if cfg else "")
                or sup_state_code
            )
            pos_code, pos_name = resolve_state_code(state_code=fallback_pos)

        if sup_state_code and pos_code:
            if sup_state_code != pos_code:
                supply_type = "inter"
            elif STATE_BY_CODE.get(pos_code, ("", False))[1]:
                supply_type = "ut"
            else:
                supply_type = "intra"
        else:
            supply_type = cfg.tax_scope if cfg else "intra"
            if not pos_code and sup_state_code:
                pos_code, pos_name = sup_state_code, sup_state_name

        return {
            "supplier_gstin": supplier_gstin,
            "supplier_state_code": sup_state_code,
            "supplier_state_name": sup_state_name,
            "party_gstin": cust_gstin,
            "place_of_supply_code": pos_code,
            "place_of_supply": f"{pos_code} - {pos_name}".strip(" -") if pos_code else (pos_name or sup_state_name or ""),
            "supply_type": supply_type,
            "is_b2b": bool(cust_gstin),
            "reg": reg,
        }

    @staticmethod
    def resolve_product_tax(product: Product, cfg: StoreSettings, *, on_date=None) -> dict:
        d = on_date or timezone.localdate()
        tax_cat = getattr(product, "tax_category", "taxable") or "taxable"
        if getattr(product, "is_exempt", False):
            tax_cat = "exempt"

        if not cfg.gst_enabled or cfg.gst_registration_type in ("unregistered", "composition"):
            return {
                "tax_category": tax_cat,
                "gst_rate": ZERO,
                "cess_rate": ZERO,
                "hsn_code": (product.hsn_code or "").strip(),
                "unit": (getattr(product, "unit", "") or "PCS").strip(),
            }

        if tax_cat in ("exempt", "nil_rated", "non_gst"):
            return {
                "tax_category": tax_cat,
                "gst_rate": ZERO,
                "cess_rate": ZERO,
                "hsn_code": (product.hsn_code or "").strip(),
                "unit": (getattr(product, "unit", "") or "PCS").strip(),
            }

        # Effective-date rule check
        if getattr(product, "tax_effective_from", None) and d < product.tax_effective_from:
            rate = Decimal(cfg.default_gst_rate or ZERO) if cfg.gst_enabled else ZERO
            return {
                "tax_category": "taxable",
                "gst_rate": rate.quantize(DECIMAL_2),
                "cess_rate": ZERO,
                "hsn_code": (product.hsn_code or "").strip(),
                "unit": (getattr(product, "unit", "") or "PCS").strip(),
            }

        linked_rate = getattr(product, "gst_tax_rate", None)
        if linked_rate is not None and linked_rate.is_effective_on(d):
            return {
                "tax_category": linked_rate.tax_category,
                "gst_rate": linked_rate.total_gst_rate,
                "cess_rate": Decimal(linked_rate.cess_rate or ZERO).quantize(DECIMAL_2),
                "hsn_code": (product.hsn_code or "").strip(),
                "unit": (getattr(product, "unit", "") or "PCS").strip(),
            }

        rate = Decimal(product.gst_rate if cfg.product_level_tax else cfg.default_gst_rate)
        cess = Decimal(getattr(product, "cess_rate", ZERO) or ZERO)
        return {
            "tax_category": tax_cat,
            "gst_rate": rate.quantize(DECIMAL_2),
            "cess_rate": cess.quantize(DECIMAL_2),
            "hsn_code": (product.hsn_code or "").strip(),
            "unit": (getattr(product, "unit", "") or "PCS").strip(),
        }

    @classmethod
    def calculate_invoice(
        cls,
        *,
        store: Store,
        cfg: StoreSettings,
        items: list[dict],
        invoice_discount=ZERO,
        customer=None,
        supplier=None,
        party_gstin: str = "",
        explicit_pos_code: str = "",
        is_reverse_charge: bool | None = None,
        on_date=None,
        round_off: bool = False,
    ) -> dict:
        ctx = cls.resolve_supply_context(
            store, cfg, customer=customer, supplier=supplier,
            party_gstin=party_gstin, explicit_pos_code=explicit_pos_code,
        )
        supply_type = ctx["supply_type"]
        rcm = bool(is_reverse_charge if is_reverse_charge is not None else (cfg.enable_reverse_charge and ctx["is_b2b"]))

        prepared = []
        total_pre_inv_disc = ZERO
        gross_total = ZERO
        line_disc_total = ZERO

        for row in items:
            prod = row["product"]
            qty = Decimal(str(row["qty"])).quantize(DECIMAL_2, rounding=ROUND_HALF_UP)
            if qty <= ZERO:
                raise GSTError("Quantity must be greater than zero.")
            unit_price = money(row.get("unit_price", prod.sell_price))
            line_disc = money(row.get("line_discount", ZERO))
            gross_line = (qty * unit_price).quantize(DECIMAL_2, rounding=ROUND_HALF_UP)
            if line_disc > gross_line:
                raise GSTError(f"Line discount cannot exceed line amount for {prod.name}.")
            net_pre = (gross_line - line_disc).quantize(DECIMAL_2)

            if "gst_rate_override" in row and row["gst_rate_override"] is not None:
                gst_rate = money(row["gst_rate_override"])
                cess_rate = money(row.get("cess_rate_override", getattr(prod, "cess_rate", ZERO)))
                tax_cat = row.get("tax_category", getattr(prod, "tax_category", "taxable"))
                hsn_code = (row.get("hsn_code") or prod.hsn_code or "").strip()
                unit = (row.get("unit") or getattr(prod, "unit", "") or "PCS").strip()
            else:
                meta = cls.resolve_product_tax(prod, cfg, on_date=on_date)
                gst_rate = meta["gst_rate"]
                cess_rate = meta["cess_rate"]
                tax_cat = meta["tax_category"]
                hsn_code = (row.get("hsn_code") or meta["hsn_code"]).strip()
                unit = meta["unit"]

            prod_incl = getattr(prod, "tax_inclusive", None)
            if row.get("inclusive") is not None:
                is_inclusive = bool(row["inclusive"])
            elif prod_incl is not None:
                is_inclusive = bool(prod_incl)
            else:
                is_inclusive = cfg.tax_calc_mode == "inclusive"

            gross_total += gross_line
            line_disc_total += line_disc
            total_pre_inv_disc += net_pre
            prepared.append({
                "product": prod,
                "qty": qty,
                "unit_price": unit_price,
                "gross_line": gross_line,
                "line_discount": line_disc,
                "net_pre": net_pre,
                "gst_rate": gst_rate,
                "cess_rate": cess_rate,
                "tax_category": tax_cat,
                "hsn_code": hsn_code,
                "unit": unit,
                "inclusive": is_inclusive,
            })

        inv_disc = money(invoice_discount)
        if inv_disc > total_pre_inv_disc:
            raise GSTError("Invoice discount cannot exceed total bill amount.")

        # Proportional invoice-level discount allocation before tax
        allocs = []
        if inv_disc > ZERO and total_pre_inv_disc > ZERO:
            running = ZERO
            last_pos_idx = -1
            for idx, ln in enumerate(prepared):
                if ln["net_pre"] > ZERO:
                    last_pos_idx = idx
                part = (inv_disc * ln["net_pre"] / total_pre_inv_disc).quantize(DECIMAL_2, rounding=ROUND_HALF_UP)
                part = min(part, ln["net_pre"])
                allocs.append(part)
                running += part
            if last_pos_idx >= 0 and running != inv_disc:
                diff = inv_disc - running
                allocs[last_pos_idx] = max(ZERO, min(prepared[last_pos_idx]["net_pre"], allocs[last_pos_idx] + diff))
        else:
            allocs = [ZERO] * len(prepared)

        out_lines = []
        sum_taxable = ZERO
        sum_cgst = ZERO
        sum_sgst = ZERO
        sum_igst = ZERO
        sum_utgst = ZERO
        sum_cess = ZERO
        sum_tax = ZERO
        sum_final = ZERO

        for ln, inv_alloc in zip(prepared, allocs):
            net_amt = (ln["net_pre"] - inv_alloc).quantize(DECIMAL_2)
            total_disc = (ln["line_discount"] + inv_alloc).quantize(DECIMAL_2)
            gst_rate = ln["gst_rate"]
            cess_rate = ln["cess_rate"]
            combined = gst_rate + cess_rate

            if combined <= ZERO:
                taxable = net_amt
                gst_amt = ZERO
                cess_amt = ZERO
                line_final = net_amt
            elif ln["inclusive"]:
                taxable = (net_amt * Decimal("100") / (Decimal("100") + combined)).quantize(DECIMAL_2, rounding=ROUND_HALF_UP)
                total_line_tax = (net_amt - taxable).quantize(DECIMAL_2)
                if cess_rate > ZERO:
                    cess_amt = (total_line_tax * cess_rate / combined).quantize(DECIMAL_2, rounding=ROUND_HALF_UP)
                    gst_amt = (total_line_tax - cess_amt).quantize(DECIMAL_2)
                else:
                    cess_amt = ZERO
                    gst_amt = total_line_tax
                line_final = net_amt
            else:
                taxable = net_amt
                gst_amt = (taxable * gst_rate / Decimal("100")).quantize(DECIMAL_2, rounding=ROUND_HALF_UP)
                cess_amt = (taxable * cess_rate / Decimal("100")).quantize(DECIMAL_2, rounding=ROUND_HALF_UP)
                line_final = (taxable + gst_amt + cess_amt).quantize(DECIMAL_2)

            cgst_rate = sgst_rate = igst_rate = utgst_rate = ZERO
            cgst_amt = sgst_amt = igst_amt = utgst_amt = ZERO
            if gst_rate > ZERO:
                if supply_type == "inter":
                    igst_rate = gst_rate
                    igst_amt = gst_amt
                elif supply_type == "ut":
                    half = (gst_rate / Decimal("2")).quantize(DECIMAL_2, rounding=ROUND_HALF_UP)
                    cgst_rate = half
                    utgst_rate = (gst_rate - half).quantize(DECIMAL_2)
                    cgst_amt = (gst_amt / Decimal("2")).quantize(DECIMAL_2, rounding=ROUND_HALF_UP)
                    utgst_amt = (gst_amt - cgst_amt).quantize(DECIMAL_2)
                else:
                    half = (gst_rate / Decimal("2")).quantize(DECIMAL_2, rounding=ROUND_HALF_UP)
                    cgst_rate = half
                    sgst_rate = (gst_rate - half).quantize(DECIMAL_2)
                    cgst_amt = (gst_amt / Decimal("2")).quantize(DECIMAL_2, rounding=ROUND_HALF_UP)
                    sgst_amt = (gst_amt - cgst_amt).quantize(DECIMAL_2)

            line_tax_total = (gst_amt + cess_amt).quantize(DECIMAL_2)
            sum_taxable += taxable
            sum_cgst += cgst_amt
            sum_sgst += sgst_amt
            sum_igst += igst_amt
            sum_utgst += utgst_amt
            sum_cess += cess_amt
            sum_tax += line_tax_total
            sum_final += line_final

            out_lines.append({
                **ln,
                "discount_amount": total_disc,
                "taxable_amount": taxable,
                "cgst_rate": cgst_rate,
                "sgst_rate": sgst_rate,
                "igst_rate": igst_rate,
                "utgst_rate": utgst_rate,
                "cgst_amount": cgst_amt,
                "sgst_amount": sgst_amt,
                "igst_amount": igst_amt,
                "utgst_amount": utgst_amt,
                "cess_amount": cess_amt,
                "tax_amount": line_tax_total,
                "final_amount": line_final,
            })

        total_discount = (line_disc_total + inv_disc).quantize(DECIMAL_2)
        round_off_amt = ZERO
        final_amount = sum_final
        if round_off:
            rounded = sum_final.quantize(Decimal("1"), rounding=ROUND_HALF_UP).quantize(DECIMAL_2)
            round_off_amt = (rounded - sum_final).quantize(DECIMAL_2)
            final_amount = rounded

        return {
            **ctx,
            "is_reverse_charge": rcm,
            "gross_amount": gross_total.quantize(DECIMAL_2),
            "discount_amount": total_discount,
            "taxable_amount": sum_taxable.quantize(DECIMAL_2),
            "cgst": sum_cgst.quantize(DECIMAL_2),
            "sgst": sum_sgst.quantize(DECIMAL_2),
            "igst": sum_igst.quantize(DECIMAL_2),
            "utgst": sum_utgst.quantize(DECIMAL_2),
            "cess": sum_cess.quantize(DECIMAL_2),
            "total_tax": sum_tax.quantize(DECIMAL_2),
            "round_off": round_off_amt,
            "final_amount": final_amount,
            "lines": out_lines,
        }


def seed_default_tax_rates(shop):
    if GSTTaxRate.objects.filter(shop=shop).exists():
        return
    today = timezone.localdate()
    specs = [
        ("GST 0% (Zero Rated)", GSTTaxRate.TaxCategory.TAXABLE, "0", "0", "0"),
        ("GST 5% (2.5% + 2.5%)", GSTTaxRate.TaxCategory.TAXABLE, "2.50", "2.50", "5.00"),
        ("GST 12% (6% + 6%)", GSTTaxRate.TaxCategory.TAXABLE, "6.00", "6.00", "12.00"),
        ("GST 18% (9% + 9%)", GSTTaxRate.TaxCategory.TAXABLE, "9.00", "9.00", "18.00"),
        ("GST 28% (14% + 14%)", GSTTaxRate.TaxCategory.TAXABLE, "14.00", "14.00", "28.00"),
        ("Exempt Supply (0%)", GSTTaxRate.TaxCategory.EXEMPT, "0", "0", "0"),
        ("Nil-Rated Supply (0%)", GSTTaxRate.TaxCategory.NIL_RATED, "0", "0", "0"),
        ("Non-GST Supply", GSTTaxRate.TaxCategory.NON_GST, "0", "0", "0"),
    ]
    GSTTaxRate.objects.bulk_create([
        GSTTaxRate(
            shop=shop,
            name=name,
            tax_category=cat,
            cgst_rate=Decimal(c),
            sgst_rate=Decimal(s),
            igst_rate=Decimal(i),
            utgst_rate=Decimal(s),
            effective_from=today,
        )
        for name, cat, c, s, i in specs
    ])


def _next_return_no(shop) -> str:
    n = SalesReturn.objects.filter(shop=shop).count() + 1
    while True:
        cand = f"SR-{n:05d}"
        if not SalesReturn.objects.filter(shop=shop, return_no=cand).exists():
            return cand
        n += 1


def _next_credit_note_no(shop) -> str:
    fy = financial_year_for_date()
    n = CreditNote.objects.filter(shop=shop).count() + 1
    while True:
        cand = f"CN/{fy}/{n:04d}"
        if not CreditNote.objects.filter(shop=shop, note_no=cand).exists():
            return cand
        n += 1


def _next_debit_note_no(shop) -> str:
    fy = financial_year_for_date()
    n = DebitNote.objects.filter(shop=shop).count() + 1
    while True:
        cand = f"DN/{fy}/{n:04d}"
        if not DebitNote.objects.filter(shop=shop, note_no=cand).exists():
            return cand
        n += 1


@transaction.atomic
def create_sales_return(
    shop,
    store: Store,
    actor,
    *,
    sale: Sale,
    items_data: list[dict],
    reason: str,
    refund_mode: str = SalesReturn.RefundMode.CASH,
    return_date=None,
) -> SalesReturn:
    locked_sale = Sale.objects.select_for_update().get(shop=shop, pk=sale.pk)
    if locked_sale.is_void:
        raise GSTError("Cannot create a sales return on a voided invoice.")
    effective_store = locked_sale.store or store
    cfg = StoreSettings.for_store(effective_store)
    if not cfg.enable_sales_returns:
        raise GSTError("Sales returns are disabled in Store Settings.")
    clean_reason = (reason or "").strip()
    if not clean_reason:
        raise GSTError("Return reason is required.")
    if not items_data:
        raise GSTError("Select at least one product quantity to return.")

    sale_items = {it.pk: it for it in SaleItem.objects.select_for_update().filter(sale=locked_sale).select_related("product")}
    ret_lines = []
    sum_taxable = ZERO
    sum_cgst = ZERO
    sum_sgst = ZERO
    sum_igst = ZERO
    sum_utgst = ZERO
    sum_cess = ZERO
    sum_tax = ZERO
    sum_total = ZERO

    for row in items_data:
        si = sale_items.get(int(row["sale_item_id"]))
        if si is None:
            raise GSTError("Invalid invoice item selected.")
        qty = Decimal(str(row["qty"])).quantize(DECIMAL_2, rounding=ROUND_HALF_UP)
        if qty <= ZERO:
            continue
        if qty > si.returnable_qty:
            raise GSTError(f"Return qty ({qty}) exceeds remaining returnable qty ({si.returnable_qty}) for {si.product.name}.")

        ratio = qty / si.qty
        # Preserve EXACT historical tax split saved at time of sale (never recalculate from current product rates)
        taxable_base = si.taxable_amount if si.taxable_amount > ZERO else si.line_total
        line_taxable = (taxable_base * ratio).quantize(DECIMAL_2, rounding=ROUND_HALF_UP)
        line_cgst = (si.cgst_amount * ratio).quantize(DECIMAL_2, rounding=ROUND_HALF_UP)
        line_sgst = (si.sgst_amount * ratio).quantize(DECIMAL_2, rounding=ROUND_HALF_UP)
        line_igst = (si.igst_amount * ratio).quantize(DECIMAL_2, rounding=ROUND_HALF_UP)
        line_utgst = (si.utgst_amount * ratio).quantize(DECIMAL_2, rounding=ROUND_HALF_UP)
        line_cess = (si.cess_amount * ratio).quantize(DECIMAL_2, rounding=ROUND_HALF_UP)
        if si.tax_amount > ZERO:
            line_tax = (line_cgst + line_sgst + line_igst + line_utgst + line_cess).quantize(DECIMAL_2)
        elif si.gst_rate > ZERO:
            # Legacy sales without split snapshot still preserve si.gst_rate
            line_tax = (line_taxable * si.gst_rate / (Decimal("100") + si.gst_rate)).quantize(DECIMAL_2, rounding=ROUND_HALF_UP)
            line_taxable = (line_taxable - line_tax).quantize(DECIMAL_2)
            if locked_sale.supply_type == "inter":
                line_igst = line_tax
            else:
                line_cgst = (line_tax / Decimal("2")).quantize(DECIMAL_2, rounding=ROUND_HALF_UP)
                line_sgst = (line_tax - line_cgst).quantize(DECIMAL_2)
        else:
            line_tax = ZERO

        line_tot = (line_taxable + line_tax).quantize(DECIMAL_2)
        sum_taxable += line_taxable
        sum_cgst += line_cgst
        sum_sgst += line_sgst
        sum_igst += line_igst
        sum_utgst += line_utgst
        sum_cess += line_cess
        sum_tax += line_tax
        sum_total += line_tot
        ret_lines.append({
            "sale_item": si,
            "product": si.product,
            "hsn_code": si.hsn_code or si.product.hsn_code or "",
            "qty": qty,
            "unit_price": (line_tot / qty).quantize(DECIMAL_2, rounding=ROUND_HALF_UP),
            "gst_rate": si.gst_rate,
            "cgst_rate": si.cgst_rate,
            "sgst_rate": si.sgst_rate,
            "igst_rate": si.igst_rate,
            "utgst_rate": si.utgst_rate,
            "cess_rate": si.cess_rate,
            "taxable_amount": line_taxable,
            "cgst_amount": line_cgst,
            "sgst_amount": line_sgst,
            "igst_amount": line_igst,
            "utgst_amount": line_utgst,
            "cess_amount": line_cess,
            "tax_amount": line_tax,
            "line_total": line_tot,
        })

    if not ret_lines or sum_total <= ZERO:
        raise GSTError("Select a positive quantity to return.")

    ret_no = _next_return_no(shop)
    sret = SalesReturn.objects.create(
        shop=shop,
        store=effective_store,
        sale=locked_sale,
        customer=locked_sale.customer,
        return_no=ret_no,
        return_date=return_date or timezone.localdate(),
        reason=clean_reason,
        refund_mode=refund_mode,
        taxable_amount=sum_taxable,
        cgst_amount=sum_cgst,
        sgst_amount=sum_sgst,
        igst_amount=sum_igst,
        utgst_amount=sum_utgst,
        cess_amount=sum_cess,
        tax_amount=sum_tax,
        total=sum_total,
        created_by=actor,
    )
    for ln in ret_lines:
        SalesReturnItem.objects.create(sales_return=sret, **ln)
        si = ln["sale_item"]
        si.returned_qty = (si.returned_qty + ln["qty"]).quantize(DECIMAL_2)
        si.save(update_fields=["returned_qty"])
        StockMovement.objects.create(
            shop=shop,
            store=effective_store,
            product=ln["product"],
            qty=ln["qty"],
            kind=StockMovement.Kind.SALE,
            note=f"Sales Return {ret_no} ({locked_sale.invoice_no})",
        )

    cn = CreditNote.objects.create(
        shop=shop,
        store=effective_store,
        note_no=_next_credit_note_no(shop),
        issue_date=sret.return_date,
        sale=locked_sale,
        sales_return=sret,
        customer=locked_sale.customer,
        party_name=locked_sale.customer.name if locked_sale.customer else "Walk-in Customer",
        party_gstin=locked_sale.customer_gstin_snapshot or (locked_sale.customer.tax_number if locked_sale.customer else ""),
        place_of_supply_code=locked_sale.place_of_supply_code,
        supply_type=locked_sale.supply_type,
        taxable_amount=sum_taxable,
        cgst_amount=sum_cgst,
        sgst_amount=sum_sgst,
        igst_amount=sum_igst,
        utgst_amount=sum_utgst,
        cess_amount=sum_cess,
        total=sum_total,
        reason=f"Sales return {ret_no}: {clean_reason}"[:255],
        created_by=actor,
    )

    if refund_mode == SalesReturn.RefundMode.CREDIT_NOTE and locked_sale.customer_id:
        cust = Customer.objects.select_for_update().get(pk=locked_sale.customer_id)
        if cust.credit_balance > ZERO:
            reduce = min(cust.credit_balance, sum_total)
            cust.credit_balance = (cust.credit_balance - reduce).quantize(DECIMAL_2)
            cust.save(update_fields=["credit_balance"])
            CustomerCreditLedger.objects.create(
                shop=shop,
                store=effective_store,
                customer=cust,
                sale=locked_sale,
                entry_type=CustomerCreditLedger.EntryType.VOID_REVERSAL,
                delta=-reduce,
                balance_after=cust.credit_balance,
                reference_no=cn.note_no[:32],
                note=f"Adjusted via Credit Note {cn.note_no}",
                created_by=actor,
            )
    elif refund_mode == SalesReturn.RefundMode.CASH:
        from apps.cash.models import CashMovement
        from apps.cash.services import CashError, active_shift_for_checkout, record_movement
        shift = active_shift_for_checkout(shop, effective_store, actor)
        if shift is not None:
            try:
                record_movement(
                    shop,
                    shift,
                    actor,
                    movement_type=CashMovement.MovementType.CASH_REFUND,
                    amount=sum_total,
                    reason=f"Sales return {ret_no} ({locked_sale.invoice_no})",
                    reference_sale=locked_sale,
                )
            except CashError:
                pass

    GSTAuditLog.objects.create(
        shop=shop,
        user=actor,
        action="sales_return.create",
        target_type="SalesReturn",
        target_id=str(sret.pk),
        details={"sale_invoice": locked_sale.invoice_no, "credit_note": cn.note_no, "total": str(sum_total)},
        note=clean_reason[:255],
    )
    return sret


@transaction.atomic
def create_debit_note_for_purchase_return(purchase_return: PurchaseReturn, actor=None) -> DebitNote | None:
    if DebitNote.objects.filter(purchase_return=purchase_return).exists():
        return purchase_return.debit_note
    p = purchase_return.purchase
    shop = purchase_return.shop
    tax_amt = purchase_return.tax_amount or ZERO
    if p.supply_type == "inter":
        cgst = sgst = utgst = ZERO
        igst = tax_amt
    elif p.supply_type == "ut":
        cgst = (tax_amt / Decimal("2")).quantize(DECIMAL_2, rounding=ROUND_HALF_UP)
        utgst = (tax_amt - cgst).quantize(DECIMAL_2)
        sgst = igst = ZERO
    else:
        cgst = (tax_amt / Decimal("2")).quantize(DECIMAL_2, rounding=ROUND_HALF_UP)
        sgst = (tax_amt - cgst).quantize(DECIMAL_2)
        igst = utgst = ZERO

    return DebitNote.objects.create(
        shop=shop,
        store=purchase_return.store or p.store,
        note_no=_next_debit_note_no(shop),
        issue_date=purchase_return.return_date,
        purchase=p,
        purchase_return=purchase_return,
        supplier=purchase_return.supplier,
        party_name=purchase_return.supplier.name,
        party_gstin=p.supplier_gstin or purchase_return.supplier.tax_number,
        place_of_supply_code=p.place_of_supply_code,
        supply_type=p.supply_type,
        taxable_amount=purchase_return.subtotal,
        cgst_amount=cgst,
        sgst_amount=sgst,
        igst_amount=igst,
        utgst_amount=utgst,
        cess_amount=ZERO,
        total=purchase_return.total,
        reason=f"Purchase Return {purchase_return.return_no}: {purchase_return.get_reason_display()}"[:255],
        created_by=actor,
    )


@transaction.atomic
def classify_purchase_itc(
    shop,
    purchase_id: int,
    new_status: str,
    actor,
    *,
    reason: str = "",
    cgst_adj=ZERO,
    sgst_adj=ZERO,
    igst_adj=ZERO,
    utgst_adj=ZERO,
    cess_adj=ZERO,
) -> Purchase:
    valid = {c[0] for c in Purchase.ITCStatus.choices}
    if new_status not in valid:
        raise GSTError("Invalid ITC classification status.")
    p = Purchase.objects.select_for_update().get(shop=shop, pk=purchase_id)
    prev = p.itc_status
    clean_reason = (reason or "").strip() or f"Reclassified ITC from {prev} to {new_status}"
    p.itc_status = new_status
    p.save(update_fields=["itc_status"])
    ITCAdjustment.objects.create(
        shop=shop,
        purchase=p,
        previous_status=prev,
        new_status=new_status,
        cgst_adj=money(cgst_adj),
        sgst_adj=money(sgst_adj),
        igst_adj=money(igst_adj),
        utgst_adj=money(utgst_adj),
        cess_adj=money(cess_adj),
        reason=clean_reason[:255],
        adjusted_by=actor,
    )
    GSTAuditLog.objects.create(
        shop=shop,
        user=actor,
        action="itc.classify",
        target_type="Purchase",
        target_id=str(p.pk),
        details={"bill_no": p.bill_no, "from": prev, "to": new_status},
        note=clean_reason[:255],
    )
    return p


def _sale_tax_split(sale: Sale) -> tuple[Decimal, Decimal, Decimal, Decimal, Decimal, Decimal]:
    """Return (taxable, cgst, sgst, igst, utgst, cess) supporting legacy sales seamlessly."""
    if sale.taxable_amount > ZERO or sale.cgst_amount > ZERO or sale.sgst_amount > ZERO or sale.igst_amount > ZERO or sale.utgst_amount > ZERO:
        return (
            sale.taxable_amount,
            sale.cgst_amount,
            sale.sgst_amount,
            sale.igst_amount,
            sale.utgst_amount,
            sale.cess_amount,
        )
    taxable = (sale.total - sale.tax).quantize(DECIMAL_2)
    if sale.supply_type == "inter":
        return taxable, ZERO, ZERO, sale.tax, ZERO, ZERO
    if sale.supply_type == "ut":
        c = (sale.tax / Decimal("2")).quantize(DECIMAL_2, rounding=ROUND_HALF_UP)
        return taxable, c, ZERO, ZERO, (sale.tax - c).quantize(DECIMAL_2), ZERO
    c = (sale.tax / Decimal("2")).quantize(DECIMAL_2, rounding=ROUND_HALF_UP)
    return taxable, c, (sale.tax - c).quantize(DECIMAL_2), ZERO, ZERO, ZERO


def _purchase_tax_split(purchase: Purchase) -> tuple[Decimal, Decimal, Decimal, Decimal, Decimal, Decimal]:
    if purchase.cgst_amount > ZERO or purchase.sgst_amount > ZERO or purchase.igst_amount > ZERO or purchase.utgst_amount > ZERO:
        return (
            purchase.subtotal,
            purchase.cgst_amount,
            purchase.sgst_amount,
            purchase.igst_amount,
            purchase.utgst_amount,
            purchase.cess_amount,
        )
    taxable = max(ZERO, (purchase.subtotal - purchase.discount).quantize(DECIMAL_2))
    t = purchase.tax_amount or ZERO
    if purchase.supply_type == "inter":
        return taxable, ZERO, ZERO, t, ZERO, ZERO
    if purchase.supply_type == "ut":
        c = (t / Decimal("2")).quantize(DECIMAL_2, rounding=ROUND_HALF_UP)
        return taxable, c, ZERO, ZERO, (t - c).quantize(DECIMAL_2), ZERO
    c = (t / Decimal("2")).quantize(DECIMAL_2, rounding=ROUND_HALF_UP)
    return taxable, c, (t - c).quantize(DECIMAL_2), ZERO, ZERO, ZERO


def build_gst_dashboard(shop, start, end, store=None) -> dict:
    sq = Store.scoped_q(store) if store is not None else Q()
    sales_qs = Sale.objects.filter(sq, shop=shop, is_void=False, created_at__date__range=(start, end)).prefetch_related("items")

    sales_summary = {
        "total_sales": ZERO,
        "taxable_sales": ZERO,
        "exempt_sales": ZERO,
        "nil_rated_sales": ZERO,
        "cgst": ZERO,
        "sgst": ZERO,
        "igst": ZERO,
        "utgst": ZERO,
        "cess": ZERO,
        "total_tax": ZERO,
        "b2b_count": 0,
        "b2c_count": 0,
    }
    for s in sales_qs:
        sales_summary["total_sales"] += s.total
        tx, cg, sg, ig, ut, cs = _sale_tax_split(s)
        sales_summary["taxable_sales"] += tx
        sales_summary["cgst"] += cg
        sales_summary["sgst"] += sg
        sales_summary["igst"] += ig
        sales_summary["utgst"] += ut
        sales_summary["cess"] += cs
        sales_summary["total_tax"] += cg + sg + ig + ut + cs
        if s.invoice_type == "b2b" or s.customer_gstin_snapshot:
            sales_summary["b2b_count"] += 1
        else:
            sales_summary["b2c_count"] += 1
        for it in s.items.all():
            if it.tax_category == "exempt":
                sales_summary["exempt_sales"] += it.taxable_amount or it.line_total
            elif it.tax_category == "nil_rated":
                sales_summary["nil_rated_sales"] += it.taxable_amount or it.line_total

    # Subtract Credit Notes issued in period from net liability display
    cns = CreditNote.objects.filter(sq, shop=shop, issue_date__range=(start, end))
    cn_tax = ZERO
    for cn in cns:
        cn_tax += cn.cgst_amount + cn.sgst_amount + cn.igst_amount + cn.utgst_amount + cn.cess_amount

    purchases_qs = Purchase.objects.filter(sq, shop=shop, status=Purchase.Status.POSTED, date__range=(start, end))
    pur_summary = {
        "total_purchases": ZERO,
        "taxable": ZERO,
        "cgst": ZERO,
        "sgst": ZERO,
        "igst": ZERO,
        "utgst": ZERO,
        "cess": ZERO,
        "recorded_input_tax": ZERO,
        "eligible_itc": ZERO,
        "ineligible_itc": ZERO,
        "unverified_itc": ZERO,
    }
    for p in purchases_qs:
        pur_summary["total_purchases"] += p.total
        tx, cg, sg, ig, ut, cs = _purchase_tax_split(p)
        pur_summary["taxable"] += tx
        pur_summary["cgst"] += cg
        pur_summary["sgst"] += sg
        pur_summary["igst"] += ig
        pur_summary["utgst"] += ut
        pur_summary["cess"] += cs
        tot_p_tax = cg + sg + ig + ut + cs
        pur_summary["recorded_input_tax"] += tot_p_tax
        if p.itc_status == Purchase.ITCStatus.ELIGIBLE:
            pur_summary["eligible_itc"] += tot_p_tax
        elif p.itc_status == Purchase.ITCStatus.INELIGIBLE:
            pur_summary["ineligible_itc"] += tot_p_tax
        else:
            pur_summary["unverified_itc"] += tot_p_tax

    net_output_tax = max(ZERO, (sales_summary["total_tax"] - cn_tax).quantize(DECIMAL_2))
    net_payable_est = max(ZERO, (net_output_tax - pur_summary["eligible_itc"]).quantize(DECIMAL_2))
    return {
        "sales": sales_summary,
        "purchases": pur_summary,
        "credit_note_tax": cn_tax,
        "net_output_tax": net_output_tax,
        "net_payable_est": net_payable_est,
    }


GST_REPORTS = [
    ("gstr1", "GSTR-1 Preparation Summary", "Outward supplies summary (B2B, B2C, CDNR, HSN, Exempt) for manual portal preparation."),
    ("gstr3b", "GSTR-3B Preparation Summary", "Monthly summary of outward supplies, reverse charge, eligible ITC, and net tax payable."),
    ("b2b-sales", "B2B Sales Report", "Tax invoices issued to GST-registered business customers."),
    ("b2c-sales", "B2C Sales Report", "Retail invoices issued to unregistered / walk-in customers."),
    ("hsn-summary", "HSN / SAC Sales Summary", "HSN-wise quantity, taxable value, and GST split across all sales."),
    ("credit-notes", "Credit Note Register", "Sales returns and credit notes with original GST reversal."),
    ("debit-notes", "Debit Note Register", "Purchase returns and debit notes against suppliers."),
    ("exempt-nil", "Exempt, Nil & Non-GST Supplies", "Zero-rated, exempt, nil-rated, and non-GST sales breakdown."),
    ("purchase-register", "GST Purchase Register", "Supplier invoices, GSTINs, input CGST/SGST/IGST, and ITC classification."),
    ("itc-register", "Input Tax Credit (ITC) Register", "Recorded input tax vs. Eligible, Ineligible, and Unverified ITC."),
    ("tax-liability", "Tax Liability Summary", "Output tax minus credit notes and eligible ITC."),
    ("sales-tax-summary", "Sales Tax Summary", "Invoice-level outward GST liability breakdown."),
    ("rate-wise-sales", "GST Rate-wise Sales Report", "Sales grouped by GST slab percentage."),
]
GST_REPORTS_BY_SLUG = {s: (t, d) for s, t, d in GST_REPORTS}


def _fmt(v) -> str:
    return f"{Decimal(v or 0):.2f}"


def build_gst_report(shop, slug: str, start, end, store=None) -> dict:
    if slug not in GST_REPORTS_BY_SLUG:
        raise GSTError("Unknown GST report.")
    sq = Store.scoped_q(store) if store is not None else Q()
    sales = list(
        Sale.objects.filter(sq, shop=shop, is_void=False, created_at__date__range=(start, end))
        .select_related("customer")
        .prefetch_related("items__product")
        .order_by("-created_at", "-id")
    )
    purchases = list(
        Purchase.objects.filter(sq, shop=shop, status=Purchase.Status.POSTED, date__range=(start, end))
        .select_related("supplier")
        .order_by("-date", "-id")
    )
    cns = list(CreditNote.objects.filter(sq, shop=shop, issue_date__range=(start, end)).order_by("-issue_date", "-id"))
    dns = list(DebitNote.objects.filter(sq, shop=shop, issue_date__range=(start, end)).order_by("-issue_date", "-id"))

    disclaimer = "Preparation report generated from in-app records for manual review and filing. Not submitted to GSTN."

    if slug == "gstr1":
        b2b = [s for s in sales if s.invoice_type == "b2b" or s.customer_gstin_snapshot]
        b2c = [s for s in sales if s not in b2b]
        b2b_tx = sum((_sale_tax_split(s)[0] for s in b2b), ZERO)
        b2b_tax = sum((sum(_sale_tax_split(s)[1:]) for s in b2b), ZERO)
        b2c_tx = sum((_sale_tax_split(s)[0] for s in b2c), ZERO)
        b2c_tax = sum((sum(_sale_tax_split(s)[1:]) for s in b2c), ZERO)
        cn_tx = sum((c.taxable_amount for c in cns), ZERO)
        cn_tax = sum((c.cgst_amount + c.sgst_amount + c.igst_amount + c.utgst_amount + c.cess_amount for c in cns), ZERO)
        rows = [
            ["4A/4B - B2B Supplies", str(len(b2b)), _fmt(b2b_tx), _fmt(b2b_tax), _fmt(sum((s.total for s in b2b), ZERO))],
            ["7 - B2C (Others)", str(len(b2c)), _fmt(b2c_tx), _fmt(b2c_tax), _fmt(sum((s.total for s in b2c), ZERO))],
            ["9B - Credit Notes", str(len(cns)), _fmt(cn_tx), _fmt(cn_tax), _fmt(sum((c.total for c in cns), ZERO))],
        ]
        return {
            "summary": [("Total Invoices", str(len(sales))), ("Credit Notes", str(len(cns))), ("Net Output Tax", _fmt(b2b_tax + b2c_tax - cn_tax))],
            "columns": ["GSTR-1 Table", "Documents", "Taxable Value", "Total Tax", "Invoice Value"],
            "rows": rows,
            "note": disclaimer,
            "portal_json": {
                "fp": f"{start.month:02d}{start.year}",
                "b2b": [
                    {
                        "ctin": s.customer_gstin_snapshot,
                        "inv": [{
                            "inum": s.invoice_no,
                            "idt": s.created_at.strftime("%d-%m-%Y"),
                            "val": float(s.total),
                            "pos": s.place_of_supply_code or "24",
                            "rchrg": "Y" if s.is_reverse_charge else "N",
                            "txval": float(_sale_tax_split(s)[0]),
                        }],
                    }
                    for s in b2b if s.customer_gstin_snapshot
                ],
                "b2cs_summary": {"taxable": float(b2c_tx), "tax": float(b2c_tax)},
            },
        }

    if slug == "gstr3b":
        dash = build_gst_dashboard(shop, start, end, store=store)
        ss = dash["sales"]
        ps = dash["purchases"]
        rcm_tax = sum((sum(_sale_tax_split(s)[1:]) for s in sales if s.is_reverse_charge), ZERO)
        rows = [
            ["3.1(a) Outward taxable supplies", _fmt(ss["taxable_sales"]), _fmt(ss["cgst"]), _fmt(ss["sgst"] + ss["utgst"]), _fmt(ss["igst"]), _fmt(ss["cess"])],
            ["3.1(c) Exempt / Nil-rated outward", _fmt(ss["exempt_sales"] + ss["nil_rated_sales"]), "0.00", "0.00", "0.00", "0.00"],
            ["3.1(d) Inward supplies liable to RCM", "0.00", "0.00", "0.00", _fmt(rcm_tax), "0.00"],
            ["4(A) All Other Eligible ITC (Verified)", _fmt(sum((_purchase_tax_split(p)[0] for p in purchases if p.itc_status == Purchase.ITCStatus.ELIGIBLE), ZERO)),
             _fmt(sum((_purchase_tax_split(p)[1] for p in purchases if p.itc_status == Purchase.ITCStatus.ELIGIBLE), ZERO)),
             _fmt(sum((_purchase_tax_split(p)[2] + _purchase_tax_split(p)[4] for p in purchases if p.itc_status == Purchase.ITCStatus.ELIGIBLE), ZERO)),
             _fmt(sum((_purchase_tax_split(p)[3] for p in purchases if p.itc_status == Purchase.ITCStatus.ELIGIBLE), ZERO)),
             _fmt(sum((_purchase_tax_split(p)[5] for p in purchases if p.itc_status == Purchase.ITCStatus.ELIGIBLE), ZERO))],
            ["4(D) Ineligible / Blocked ITC", _fmt(sum((_purchase_tax_split(p)[0] for p in purchases if p.itc_status == Purchase.ITCStatus.INELIGIBLE), ZERO)),
             "0.00", "0.00", _fmt(ps["ineligible_itc"]), "0.00"],
        ]
        return {
            "summary": [("Net Output Tax", _fmt(dash["net_output_tax"])), ("Eligible ITC", _fmt(ps["eligible_itc"])), ("Est. Net Cash Payable", _fmt(dash["net_payable_est"]))],
            "columns": ["GSTR-3B Section", "Taxable Value", "CGST", "SGST/UTGST", "IGST", "Cess"],
            "rows": rows,
            "note": disclaimer,
            "portal_json": {
                "ret_period": f"{start.month:02d}{start.year}",
                "sup_details": {
                    "osup_det": {"txval": float(ss["taxable_sales"]), "camt": float(ss["cgst"]), "samt": float(ss["sgst"]), "iamt": float(ss["igst"]), "csamt": float(ss["cess"])},
                },
                "itc_elg": {"eligible_itc_total": float(ps["eligible_itc"]), "ineligible_itc_total": float(ps["ineligible_itc"])},
            },
        }

    if slug in ("b2b-sales", "b2c-sales", "sales-tax-summary"):
        target = [
            s for s in sales
            if slug == "sales-tax-summary"
            or (slug == "b2b-sales" and (s.invoice_type == "b2b" or s.customer_gstin_snapshot))
            or (slug == "b2c-sales" and not (s.invoice_type == "b2b" or s.customer_gstin_snapshot))
        ]
        rows = []
        tot_tx = tot_cg = tot_sg = tot_ig = tot_val = ZERO
        for s in target:
            tx, cg, sg, ig, ut, cs = _sale_tax_split(s)
            rows.append([
                s.invoice_no,
                timezone.localtime(s.created_at).strftime("%d-%b-%Y"),
                s.customer.name if s.customer else "Walk-in",
                s.customer_gstin_snapshot or "Unregistered",
                s.place_of_supply or "Local",
                _fmt(tx), _fmt(cg), _fmt(sg + ut), _fmt(ig), _fmt(cs), _fmt(s.total),
            ])
            tot_tx += tx; tot_cg += cg; tot_sg += (sg + ut); tot_ig += ig; tot_val += s.total
        return {
            "summary": [("Invoices", str(len(rows))), ("Taxable", _fmt(tot_tx)), ("Total GST", _fmt(tot_cg + tot_sg + tot_ig)), ("Grand Total", _fmt(tot_val))],
            "columns": ["Invoice #", "Date", "Customer", "Customer GSTIN", "Place of Supply", "Taxable", "CGST", "SGST/UT", "IGST", "Cess", "Total"],
            "rows": rows,
            "note": disclaimer,
        }

    if slug == "hsn-summary":
        buckets = defaultdict(lambda: {"desc": "", "unit": "PCS", "qty": ZERO, "val": ZERO, "tx": ZERO, "cg": ZERO, "sg": ZERO, "ig": ZERO, "cs": ZERO})
        for s in sales:
            for it in s.items.all():
                hsn = (it.hsn_code or it.product.hsn_code or "UNASSIGNED").strip()
                b = buckets[hsn]
                b["desc"] = b["desc"] or it.product.name
                b["unit"] = it.unit or "PCS"
                b["qty"] += it.qty
                tx = it.taxable_amount if it.taxable_amount > ZERO else it.line_total
                b["tx"] += tx
                b["cg"] += it.cgst_amount
                b["sg"] += it.sgst_amount + it.utgst_amount
                b["ig"] += it.igst_amount
                b["cs"] += it.cess_amount
                b["val"] += (tx + it.tax_amount) if it.taxable_amount > ZERO else it.line_total
        rows = [
            [hsn, b["desc"][:32], b["unit"], _fmt(b["qty"]), _fmt(b["val"]), _fmt(b["tx"]), _fmt(b["ig"]), _fmt(b["cg"]), _fmt(b["sg"]), _fmt(b["cs"])]
            for hsn, b in sorted(buckets.items())
        ]
        return {
            "summary": [("HSN Codes", str(len(rows))), ("Total Taxable", _fmt(sum((b["tx"] for b in buckets.values()), ZERO)))],
            "columns": ["HSN / SAC", "Description", "UQC", "Total Qty", "Total Value", "Taxable Value", "IGST", "CGST", "SGST/UT", "Cess"],
            "rows": rows,
            "note": disclaimer,
        }

    if slug == "credit-notes":
        rows = [
            [c.note_no, c.issue_date.strftime("%d-%b-%Y"), c.party_name, c.party_gstin or "—", c.sale.invoice_no if c.sale else "—", _fmt(c.taxable_amount), _fmt(c.cgst_amount + c.sgst_amount + c.igst_amount + c.utgst_amount), _fmt(c.total), c.reason]
            for c in cns
        ]
        return {
            "summary": [("Credit Notes", str(len(rows))), ("Total Credit", _fmt(sum((c.total for c in cns), ZERO)))],
            "columns": ["Note #", "Date", "Customer", "GSTIN", "Orig. Invoice", "Taxable", "GST", "Total", "Reason"],
            "rows": rows,
            "note": disclaimer,
        }

    if slug == "debit-notes":
        rows = [
            [d.note_no, d.issue_date.strftime("%d-%b-%Y"), d.party_name, d.party_gstin or "—", d.purchase.bill_no if d.purchase else "—", _fmt(d.taxable_amount), _fmt(d.cgst_amount + d.sgst_amount + d.igst_amount + d.utgst_amount), _fmt(d.total), d.reason]
            for d in dns
        ]
        return {
            "summary": [("Debit Notes", str(len(rows))), ("Total Debit", _fmt(sum((d.total for d in dns), ZERO)))],
            "columns": ["Note #", "Date", "Supplier", "GSTIN", "Orig. Bill", "Taxable", "GST", "Total", "Reason"],
            "rows": rows,
            "note": disclaimer,
        }

    if slug == "exempt-nil":
        by_cat = defaultdict(lambda: {"count": 0, "qty": ZERO, "val": ZERO})
        for s in sales:
            for it in s.items.all():
                if it.tax_category in ("exempt", "nil_rated", "non_gst") or it.gst_rate == ZERO:
                    label = it.tax_category if it.tax_category != "taxable" else "zero_rate"
                    by_cat[label]["count"] += 1
                    by_cat[label]["qty"] += it.qty
                    by_cat[label]["val"] += it.taxable_amount or it.line_total
        rows = [[k.replace("_", " ").title(), str(v["count"]), _fmt(v["qty"]), _fmt(v["val"])] for k, v in sorted(by_cat.items())]
        return {
            "summary": [("Zero/Exempt Categories", str(len(rows))), ("Total Value", _fmt(sum((v["val"] for v in by_cat.values()), ZERO)))],
            "columns": ["Supply Category", "Line Items", "Total Qty", "Supply Value"],
            "rows": rows,
            "note": disclaimer,
        }

    if slug in ("purchase-register", "itc-register"):
        rows = []
        tot_tx = tot_el = tot_in = tot_un = ZERO
        for p in purchases:
            tx, cg, sg, ig, ut, cs = _purchase_tax_split(p)
            tax_sum = cg + sg + ig + ut + cs
            tot_tx += tx
            if p.itc_status == Purchase.ITCStatus.ELIGIBLE:
                tot_el += tax_sum
            elif p.itc_status == Purchase.ITCStatus.INELIGIBLE:
                tot_in += tax_sum
            else:
                tot_un += tax_sum
            rows.append([
                p.bill_no, p.date.strftime("%d-%b-%Y"), p.supplier.name, p.supplier_gstin or p.supplier.tax_number or "—",
                p.supply_type.upper(), _fmt(tx), _fmt(cg), _fmt(sg + ut), _fmt(ig), _fmt(cs), _fmt(p.total), p.get_itc_status_display(),
            ])
        return {
            "summary": [("Bills", str(len(rows))), ("Eligible ITC", _fmt(tot_el)), ("Ineligible ITC", _fmt(tot_in)), ("Unverified ITC", _fmt(tot_un))],
            "columns": ["Bill #", "Date", "Supplier", "Supplier GSTIN", "Type", "Taxable", "CGST", "SGST/UT", "IGST", "Cess", "Total", "ITC Status"],
            "rows": rows,
            "note": "Recorded input tax is strictly separated from Eligible ITC. Only bills classified Eligible count toward ITC.",
        }

    if slug == "tax-liability":
        dash = build_gst_dashboard(shop, start, end, store=store)
        ss = dash["sales"]
        ps = dash["purchases"]
        rows = [
            ["CGST", _fmt(ss["cgst"]), _fmt(sum((c.cgst_amount for c in cns), ZERO)), _fmt(sum((_purchase_tax_split(p)[1] for p in purchases if p.itc_status == Purchase.ITCStatus.ELIGIBLE), ZERO)),
             _fmt(max(ZERO, ss["cgst"] - sum((c.cgst_amount for c in cns), ZERO) - sum((_purchase_tax_split(p)[1] for p in purchases if p.itc_status == Purchase.ITCStatus.ELIGIBLE), ZERO)))],
            ["SGST / UTGST", _fmt(ss["sgst"] + ss["utgst"]), _fmt(sum((c.sgst_amount + c.utgst_amount for c in cns), ZERO)), _fmt(sum((_purchase_tax_split(p)[2] + _purchase_tax_split(p)[4] for p in purchases if p.itc_status == Purchase.ITCStatus.ELIGIBLE), ZERO)),
             _fmt(max(ZERO, (ss["sgst"] + ss["utgst"]) - sum((c.sgst_amount + c.utgst_amount for c in cns), ZERO) - sum((_purchase_tax_split(p)[2] + _purchase_tax_split(p)[4] for p in purchases if p.itc_status == Purchase.ITCStatus.ELIGIBLE), ZERO)))],
            ["IGST", _fmt(ss["igst"]), _fmt(sum((c.igst_amount for c in cns), ZERO)), _fmt(sum((_purchase_tax_split(p)[3] for p in purchases if p.itc_status == Purchase.ITCStatus.ELIGIBLE), ZERO)),
             _fmt(max(ZERO, ss["igst"] - sum((c.igst_amount for c in cns), ZERO) - sum((_purchase_tax_split(p)[3] for p in purchases if p.itc_status == Purchase.ITCStatus.ELIGIBLE), ZERO)))],
            ["Cess", _fmt(ss["cess"]), _fmt(sum((c.cess_amount for c in cns), ZERO)), _fmt(ps["cess"] if False else ZERO), _fmt(max(ZERO, ss["cess"] - sum((c.cess_amount for c in cns), ZERO)))],
        ]
        return {
            "summary": [("Net Output Tax", _fmt(dash["net_output_tax"])), ("Eligible ITC", _fmt(ps["eligible_itc"])), ("Est. Net Payable", _fmt(dash["net_payable_est"]))],
            "columns": ["Tax Head", "Output Tax", "Credit Notes (-)", "Eligible ITC (-)", "Net Est. Payable"],
            "rows": rows,
            "note": disclaimer,
        }

    # rate-wise-sales
    slabs = defaultdict(lambda: {"qty": ZERO, "tx": ZERO, "cg": ZERO, "sg": ZERO, "ig": ZERO, "cs": ZERO})
    for s in sales:
        for it in s.items.all():
            b = slabs[it.gst_rate]
            b["qty"] += it.qty
            tx = it.taxable_amount if it.taxable_amount > ZERO else it.line_total
            b["tx"] += tx
            b["cg"] += it.cgst_amount
            b["sg"] += it.sgst_amount + it.utgst_amount
            b["ig"] += it.igst_amount
            b["cs"] += it.cess_amount
    rows = [
        [f"{_fmt(rate)}%", _fmt(b["qty"]), _fmt(b["tx"]), _fmt(b["cg"]), _fmt(b["sg"]), _fmt(b["ig"]), _fmt(b["cs"])]
        for rate, b in sorted(slabs.items())
    ]
    return {
        "summary": [("GST Slabs", str(len(rows)))],
        "columns": ["GST Rate", "Qty Sold", "Taxable Value", "CGST", "SGST/UT", "IGST", "Cess"],
        "rows": rows,
        "note": disclaimer,
    }
