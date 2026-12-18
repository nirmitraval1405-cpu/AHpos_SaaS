from collections import defaultdict
from contextvars import ContextVar
from decimal import Decimal

from django.db.models import Count, DecimalField, ExpressionWrapper, F, Max, Q, Sum
from django.db.models.functions import Coalesce, TruncDate
from django.utils import timezone

from apps.catalog.models import Product, StockMovement
from apps.parties.models import Customer, Supplier
from apps.purchases.models import Purchase, PurchaseItem, PurchasePayment, PurchaseReturn
from apps.sales.models import Payment, Sale, SaleItem

ZERO = Decimal("0.00")
_active_report_store = ContextVar("active_report_store", default=None)


def _rpt_store_q(prefix=""):
    st = _active_report_store.get()
    if st is None:
        return Q()
    from apps.tenants.models import Store
    return Store.scoped_q(st, prefix)


def _money(val) -> str:
    return f"₹{Decimal(val or 0):,.2f}"


def _qty(val) -> str:
    d = Decimal(val or 0).normalize()
    s = f"{d:f}"
    return s.rstrip("0").rstrip(".") if "." in s else s


def _sale_qs(shop, start, end, *, void=False):
    qs = Sale.objects.filter(_rpt_store_q(), shop=shop, is_void=void)
    if start:
        qs = qs.filter(created_at__date__gte=start)
    if end:
        qs = qs.filter(created_at__date__lte=end)
    return qs


def _sale_item_qs(shop, start, end, *, void=False):
    qs = SaleItem.objects.filter(_rpt_store_q("sale__"), sale__shop=shop, sale__is_void=void)
    if start:
        qs = qs.filter(sale__created_at__date__gte=start)
    if end:
        qs = qs.filter(sale__created_at__date__lte=end)
    return qs


def _purchase_qs(shop, start, end):
    qs = Purchase.objects.filter(_rpt_store_q(), shop=shop)
    if start:
        qs = qs.filter(date__gte=start)
    if end:
        qs = qs.filter(date__lte=end)
    return qs


def _purchase_item_qs(shop, start, end):
    qs = PurchaseItem.objects.filter(_rpt_store_q("purchase__"), purchase__shop=shop)
    if start:
        qs = qs.filter(purchase__date__gte=start)
    if end:
        qs = qs.filter(purchase__date__lte=end)
    return qs


def _movement_qs(shop, start, end):
    qs = StockMovement.objects.filter(_rpt_store_q(), shop=shop)
    if start:
        qs = qs.filter(created_at__date__gte=start)
    if end:
        qs = qs.filter(created_at__date__lte=end)
    return qs


# --- Catalog ---
def rpt_product_list(shop, start, end):
    st = _active_report_store.get()
    products = Product.objects.filter(shop=shop).for_store(st).with_stock(store=st).select_related("category").order_by("name")
    rows = [
        [
            p.name,
            p.sku,
            p.barcode or "—",
            p.category.name if p.category else "—",
            _money(p.mrp) if p.mrp is not None else "—",
            _money(p.cost_price),
            _money(p.sell_price),
            f"{_qty(p.gst_rate)}%",
            _qty(p.stock),
        ]
        for p in products
    ]
    return {
        "summary": [("Total products", str(len(rows)))],
        "columns": ["Product", "SKU", "Barcode", "Category", "MRP", "Cost", "Sale price", "GST", "Stock"],
        "rows": rows,
    }


# --- Customers ---
def rpt_customers(shop, start, end):
    date_q = Q(sale__is_void=False)
    if start:
        date_q &= Q(sale__created_at__date__gte=start)
    if end:
        date_q &= Q(sale__created_at__date__lte=end)

    customers = Customer.objects.filter(_rpt_store_q(), shop=shop).annotate(
        orders=Count("sale", filter=date_q),
        spent=Coalesce(Sum("sale__total", filter=date_q), ZERO),
    ).order_by("-spent", "name")
    rows = [
        [
            c.code or "—",
            c.name,
            c.phone or "—",
            c.city or "—",
            "Active" if c.is_active else "Inactive",
            str(c.orders),
            _money(c.spent),
        ]
        for c in customers
    ]
    total_spent = sum((c.spent for c in customers), ZERO)
    return {
        "summary": [("Customers", str(len(rows))), ("Customer sales", _money(total_spent))],
        "columns": ["Code", "Name", "Phone", "City", "Status", "Orders", "Total spent"],
        "rows": rows,
    }


def rpt_customer_invoices(shop, start, end):
    sales = _sale_qs(shop, start, end, void=False).select_related("customer").order_by("-id")
    rows = [
        [
            s.invoice_no,
            timezone.localtime(s.created_at).strftime("%d %b %Y"),
            s.customer.name if s.customer else "Walk-in",
            _money(s.subtotal),
            _money(s.discount),
            _money(s.tax),
            _money(s.total),
        ]
        for s in sales
    ]
    grand = sum((s.total for s in sales), ZERO)
    return {
        "summary": [("Invoices", str(len(rows))), ("Total", _money(grand))],
        "columns": ["Invoice #", "Date", "Customer", "Subtotal", "Discount", "GST", "Total"],
        "rows": rows,
    }


def rpt_customer_items(shop, start, end):
    items = (
        _sale_item_qs(shop, start, end, void=False)
        .select_related("sale", "sale__customer", "product")
        .order_by("-sale_id", "id")
    )
    rows = [
        [
            timezone.localtime(it.sale.created_at).strftime("%d %b %Y"),
            it.sale.invoice_no,
            it.sale.customer.name if it.sale.customer else "Walk-in",
            it.product.name,
            _qty(it.qty),
            _money(it.price),
            _money(it.line_total),
        ]
        for it in items
    ]
    return {
        "summary": [("Line items", str(len(rows)))],
        "columns": ["Date", "Invoice #", "Customer", "Product", "Qty", "Unit price", "Total"],
        "rows": rows,
    }


# --- Sales ---
def rpt_daily_sales(shop, start, end):
    days = (
        _sale_qs(shop, start, end, void=False)
        .annotate(day=TruncDate("created_at"))
        .values("day")
        .annotate(
            bills=Count("id"),
            subtotal=Coalesce(Sum("subtotal"), ZERO),
            discount=Coalesce(Sum("discount"), ZERO),
            tax=Coalesce(Sum("tax"), ZERO),
            total=Coalesce(Sum("total"), ZERO),
        )
        .order_by("-day")
    )
    rows = [
        [
            d["day"].strftime("%d %b %Y"),
            str(d["bills"]),
            _money(d["subtotal"]),
            _money(d["discount"]),
            _money(d["tax"]),
            _money(d["total"]),
        ]
        for d in days
    ]
    net = sum((d["total"] for d in days), ZERO)
    return {
        "summary": [("Days with sales", str(len(rows))), ("Net sales", _money(net))],
        "columns": ["Date", "Bills", "Subtotal", "Discounts", "GST (incl.)", "Net sales"],
        "rows": rows,
    }


def rpt_sales_by_product(shop, start, end):
    line_expr = ExpressionWrapper(F("qty") * F("price"), output_field=DecimalField())
    items = (
        _sale_item_qs(shop, start, end, void=False)
        .values("product__name", "product__sku")
        .annotate(
            total_qty=Coalesce(Sum("qty"), ZERO),
            revenue=Coalesce(Sum(line_expr), ZERO),
        )
        .order_by("-revenue")
    )
    rows = [
        [
            r["product__name"],
            r["product__sku"],
            _qty(r["total_qty"]),
            _money((r["revenue"] / r["total_qty"]).quantize(Decimal("0.01")) if r["total_qty"] else ZERO),
            _money(r["revenue"]),
        ]
        for r in items
    ]
    total = sum((r["revenue"] for r in items), ZERO)
    return {
        "summary": [("Products sold", str(len(rows))), ("Gross revenue", _money(total))],
        "columns": ["Product", "SKU", "Qty sold", "Avg price", "Revenue"],
        "rows": rows,
    }


def rpt_sales_by_payment(shop, start, end):
    qs = Payment.objects.filter(sale__shop=shop, sale__is_void=False)
    if start:
        qs = qs.filter(sale__created_at__date__gte=start)
    if end:
        qs = qs.filter(sale__created_at__date__lte=end)
    grouped = qs.values("mode").annotate(txns=Count("id"), total=Coalesce(Sum("amount"), ZERO)).order_by("-total")
    rows = [[g["mode"].upper(), str(g["txns"]), _money(g["total"])] for g in grouped]
    collected = sum((g["total"] for g in grouped), ZERO)
    return {
        "summary": [("Payment modes", str(len(rows))), ("Total collected", _money(collected))],
        "columns": ["Payment type", "Transactions", "Amount"],
        "rows": rows,
    }


def rpt_bill_wise_gst(shop, start, end):
    sales = _sale_qs(shop, start, end, void=False).select_related("customer").order_by("-id")
    rows = [
        [
            s.invoice_no,
            timezone.localtime(s.created_at).strftime("%d %b %Y"),
            s.customer.name if s.customer else "Walk-in",
            _money(s.total - s.tax),
            _money(s.tax),
            _money(s.total),
        ]
        for s in sales
    ]
    total_tax = sum((s.tax for s in sales), ZERO)
    total_gross = sum((s.total for s in sales), ZERO)
    return {
        "summary": [("Bills", str(len(rows))), ("Taxable value", _money(total_gross - total_tax)), ("GST", _money(total_tax))],
        "columns": ["Invoice #", "Date", "Customer", "Taxable value", "GST", "Total"],
        "rows": rows,
    }


def rpt_gst_summary(shop, start, end):
    items = _sale_item_qs(shop, start, end, void=False).select_related("sale")
    buckets = defaultdict(lambda: {"qty": ZERO, "gross": ZERO, "tax": ZERO})
    for it in items:
        gross = it.line_total
        if it.sale.subtotal:
            gross = (gross * it.sale.total / it.sale.subtotal).quantize(Decimal("0.01"))
        tax = (gross * it.gst_rate / (Decimal("100") + it.gst_rate)).quantize(Decimal("0.01")) if it.gst_rate else ZERO
        b = buckets[it.gst_rate]
        b["qty"] += it.qty
        b["gross"] += gross
        b["tax"] += tax

    rows = [
        [f"{_qty(rate)}%", _qty(b["qty"]), _money(b["gross"] - b["tax"]), _money(b["tax"]), _money(b["gross"])]
        for rate, b in sorted(buckets.items())
    ]
    tot_tax = sum((b["tax"] for b in buckets.values()), ZERO)
    return {
        "summary": [("Tax slabs", str(len(rows))), ("Total GST", _money(tot_tax))],
        "columns": ["GST rate", "Qty", "Taxable value", "GST amount", "Total (incl. GST)"],
        "rows": rows,
    }


def rpt_sales_returns(shop, start, end):
    voids = _sale_qs(shop, start, end, void=True).select_related("customer").order_by("-id")
    rows = [
        [
            s.invoice_no,
            timezone.localtime(s.created_at).strftime("%d %b %Y"),
            s.customer.name if s.customer else "Walk-in",
            _money(s.total),
            s.note or "Voided bill",
        ]
        for s in voids
    ]
    total = sum((s.total for s in voids), ZERO)
    return {
        "summary": [("Returned / voided bills", str(len(rows))), ("Return value", _money(total))],
        "columns": ["Invoice #", "Date", "Customer", "Amount", "Reason / Note"],
        "rows": rows,
    }


def rpt_voided_items(shop, start, end):
    items = _sale_item_qs(shop, start, end, void=True).select_related("sale", "product").order_by("-sale_id", "id")
    rows = [
        [
            it.sale.invoice_no,
            timezone.localtime(it.sale.created_at).strftime("%d %b %Y"),
            it.product.name,
            _qty(it.qty),
            _money(it.price),
            _money(it.line_total),
        ]
        for it in items
    ]
    total = sum((it.line_total for it in items), ZERO)
    return {
        "summary": [("Voided items", str(len(rows))), ("Voided value", _money(total))],
        "columns": ["Invoice #", "Date", "Product", "Qty", "Price", "Total"],
        "rows": rows,
    }


def rpt_collected_credit(shop, start, end):
    from apps.parties.models import CustomerCreditLedger
    qs = (
        CustomerCreditLedger.objects.filter(
            _rpt_store_q(), shop=shop, entry_type=CustomerCreditLedger.EntryType.PAYMENT
        )
        .select_related("customer", "sale")
        .order_by("-created_at", "-id")
    )
    if start:
        qs = qs.filter(created_at__date__gte=start)
    if end:
        qs = qs.filter(created_at__date__lte=end)
    rows = [
        [
            timezone.localtime(entry.created_at).strftime("%d %b %Y"),
            entry.reference_no,
            entry.customer.name,
            (entry.payment_mode or "cash").upper(),
            _money(abs(entry.delta)),
            entry.note or "—",
        ]
        for entry in qs
    ]
    total = sum((abs(entry.delta) for entry in qs), ZERO)
    return {
        "summary": [("Due settlements", str(len(rows))), ("Total collected", _money(total))],
        "columns": ["Date", "Receipt #", "Customer", "Mode", "Amount", "Note"],
        "rows": rows,
    }


def rpt_discounts_granted(shop, start, end):
    sales = _sale_qs(shop, start, end, void=False).filter(discount__gt=0).select_related("customer").order_by("-id")
    rows = [
        [
            s.invoice_no,
            timezone.localtime(s.created_at).strftime("%d %b %Y"),
            s.customer.name if s.customer else "Walk-in",
            _money(s.subtotal),
            _money(s.discount),
            _money(s.total),
        ]
        for s in sales
    ]
    total_disc = sum((s.discount for s in sales), ZERO)
    return {
        "summary": [("Discounted bills", str(len(rows))), ("Total discounts", _money(total_disc))],
        "columns": ["Invoice #", "Date", "Customer", "Subtotal", "Discount", "Net total"],
        "rows": rows,
    }


def rpt_items_discounts(shop, start, end):
    items = _sale_item_qs(shop, start, end, void=False).select_related("sale", "product").order_by("-sale_id", "id")
    rows = []
    total_saved = ZERO
    for it in items:
        ref = it.product.mrp if it.product.mrp is not None else it.product.sell_price
        if it.price < ref:
            saved = ((ref - it.price) * it.qty).quantize(Decimal("0.01"))
            total_saved += saved
            rows.append([
                it.sale.invoice_no,
                timezone.localtime(it.sale.created_at).strftime("%d %b %Y"),
                it.product.name,
                _qty(it.qty),
                _money(ref),
                _money(it.price),
                _money(saved),
            ])
    return {
        "summary": [("Discounted items", str(len(rows))), ("Item savings", _money(total_saved))],
        "columns": ["Invoice #", "Date", "Product", "Qty", "MRP / List", "Sold at", "Discount"],
        "rows": rows,
    }


def rpt_stock_movement(shop, start, end):
    moves = _movement_qs(shop, start, end).select_related("product", "store").order_by("-id")[:500]
    rows = [
        [
            timezone.localtime(m.created_at).strftime("%d %b %Y %H:%M"),
            m.store.name if m.store else "Main Branch",
            m.product.name,
            m.product.sku,
            m.get_kind_display(),
            ("+" if m.qty > 0 else "") + _qty(m.qty),
            m.note or "—",
        ]
        for m in moves
    ]
    return {
        "summary": [("Movements", str(len(rows)))],
        "columns": ["Date", "Branch", "Product", "SKU", "Type", "Qty change", "Note"],
        "rows": rows,
    }


# --- Purchase ---
def rpt_purchase_products(shop, start, end):
    line_expr = ExpressionWrapper(F("qty") * F("cost_price"), output_field=DecimalField())
    items = (
        _purchase_item_qs(shop, start, end)
        .values("product__name", "product__sku")
        .annotate(total_qty=Coalesce(Sum("qty"), ZERO), total_cost=Coalesce(Sum(line_expr), ZERO))
        .order_by("-total_cost")
    )
    rows = [
        [
            r["product__name"],
            r["product__sku"],
            _qty(r["total_qty"]),
            _money((r["total_cost"] / r["total_qty"]).quantize(Decimal("0.01")) if r["total_qty"] else ZERO),
            _money(r["total_cost"]),
        ]
        for r in items
    ]
    total = sum((r["total_cost"] for r in items), ZERO)
    return {
        "summary": [("Products purchased", str(len(rows))), ("Total cost", _money(total))],
        "columns": ["Product", "SKU", "Qty", "Avg cost", "Total cost"],
        "rows": rows,
    }


def rpt_purchase_suppliers(shop, start, end):
    date_q = Q()
    if start:
        date_q &= Q(purchase__date__gte=start)
    if end:
        date_q &= Q(purchase__date__lte=end)
    suppliers = Supplier.objects.filter(shop=shop).annotate(
        bills=Count("purchase", filter=date_q),
        total=Coalesce(Sum("purchase__total", filter=date_q), ZERO),
    ).order_by("-total", "name")
    rows = [
        [s.code or "—", s.name, s.phone or "—", str(s.bills), _money(s.total)]
        for s in suppliers
    ]
    grand = sum((s.total for s in suppliers), ZERO)
    return {
        "summary": [("Suppliers", str(len(rows))), ("Total purchased", _money(grand))],
        "columns": ["Code", "Supplier", "Phone", "Bills", "Total purchased"],
        "rows": rows,
    }


def rpt_purchase_payment_types(shop, start, end):
    pays = (
        PurchasePayment.objects.filter(_rpt_store_q(), shop=shop, payment_date__range=(start, end))
        .values("payment_mode")
        .annotate(cnt=Count("id"), paid=Coalesce(Sum("amount"), ZERO), cred=Coalesce(Sum("credit_used"), ZERO))
        .order_by("-paid")
    )
    mode_labels = dict(PurchasePayment.Mode.choices)
    total_paid = sum((r["paid"] for r in pays), ZERO)
    total_cnt = sum(r["cnt"] for r in pays)
    rows = [
        [mode_labels.get(r["payment_mode"], r["payment_mode"]), str(r["cnt"]), _money(r["paid"]), _money(r["cred"])]
        for r in pays
    ]
    return {
        "summary": [("Payments", str(total_cnt)), ("Total paid", _money(total_paid))],
        "columns": ["Payment method", "Count", "Amount paid", "Credit used"],
        "rows": rows,
    }


def rpt_purchase_payment_by_supplier(shop, start, end):
    pays = (
        PurchasePayment.objects.filter(_rpt_store_q(), shop=shop, payment_date__range=(start, end))
        .values("supplier__name")
        .annotate(cnt=Count("id"), paid=Coalesce(Sum("amount"), ZERO), cred=Coalesce(Sum("credit_used"), ZERO))
        .order_by("-paid")
    )
    total_paid = sum((r["paid"] for r in pays), ZERO)
    rows = [[p["supplier__name"], str(p["cnt"]), _money(p["paid"]), _money(p["cred"])] for p in pays]
    return {
        "summary": [("Suppliers", str(len(rows))), ("Total paid", _money(total_paid))],
        "columns": ["Supplier", "Payments", "Amount paid", "Credit used"],
        "rows": rows,
    }


def rpt_unpaid_purchase(shop, start, end):
    bills = [
        b
        for b in _purchase_qs(shop, start, end)
        .filter(status=Purchase.Status.POSTED)
        .select_related("supplier")
        .order_by("due_date", "date", "id")
        if b.outstanding_amount > ZERO
    ]
    total_out = sum((b.outstanding_amount for b in bills), ZERO)
    rows = [
        [
            b.bill_no or f"#{b.pk}",
            b.date.strftime("%d %b %Y"),
            b.due_date.strftime("%d %b %Y") if b.due_date else "—",
            b.supplier.name,
            _money(b.total),
            _money(b.paid_amount),
            _money(b.outstanding_amount),
            b.payment_status_label,
        ]
        for b in bills
    ]
    return {
        "summary": [("Unpaid bills", str(len(rows))), ("Total outstanding", _money(total_out))],
        "columns": ["Bill #", "Date", "Due date", "Supplier", "Total", "Paid", "Outstanding", "Status"],
        "rows": rows,
    }


def rpt_purchase_discounts(shop, start, end):
    bills = _purchase_qs(shop, start, end).filter(discount__gt=ZERO).select_related("supplier").order_by("-date", "-id")
    total_disc = sum((b.discount for b in bills), ZERO)
    rows = [
        [b.bill_no or f"#{b.pk}", b.date.strftime("%d %b %Y"), b.supplier.name, _money(b.discount), _money(b.total)]
        for b in bills
    ]
    return {
        "summary": [("Discounted bills", str(len(rows))), ("Total discounts", _money(total_disc))],
        "columns": ["Bill #", "Date", "Supplier", "Discount", "Bill total"],
        "rows": rows,
    }


def rpt_purchased_items_discounts(shop, start, end):
    items = _purchase_item_qs(shop, start, end).select_related("purchase", "purchase__supplier", "product").order_by("-purchase_id", "id")
    rows = []
    for it in items:
        if it.cost_price < it.product.sell_price:
            margin = ((it.product.sell_price - it.cost_price) * it.qty).quantize(Decimal("0.01"))
            rows.append([
                it.purchase.date.strftime("%d %b %Y"),
                it.purchase.bill_no or f"#{it.purchase_id}",
                it.product.name,
                _qty(it.qty),
                _money(it.cost_price),
                _money(it.product.sell_price),
                _money(margin),
            ])
    return {
        "summary": [("Purchased items", str(len(rows)))],
        "columns": ["Date", "Bill #", "Product", "Qty", "Cost price", "Sale price", "Margin value"],
        "rows": rows,
    }


def rpt_purchase_invoices(shop, start, end):
    purchases = _purchase_qs(shop, start, end).select_related("supplier").prefetch_related("items").order_by("-date", "-id")
    rows = [
        [
            p.bill_no or f"#{p.pk}",
            p.date.strftime("%d %b %Y"),
            p.supplier.name,
            str(p.items.count()),
            _money(p.total),
        ]
        for p in purchases
    ]
    total = sum((p.total for p in purchases), ZERO)
    return {
        "summary": [("Invoices", str(len(rows))), ("Total", _money(total))],
        "columns": ["Bill #", "Date", "Supplier", "Items", "Total"],
        "rows": rows,
    }


def rpt_purchase_tax_rates(shop, start, end):
    line_expr = ExpressionWrapper(F("qty") * F("cost_price"), output_field=DecimalField())
    items = (
        _purchase_item_qs(shop, start, end)
        .values("gst_rate")
        .annotate(
            total_qty=Coalesce(Sum("qty"), ZERO),
            total_cost=Coalesce(Sum(line_expr), ZERO),
            total_gst=Coalesce(Sum("gst_amount"), ZERO),
        )
        .order_by("gst_rate")
    )
    rows = [
        [f"{_qty(r['gst_rate'])}%", _qty(r["total_qty"]), _money(r["total_cost"]), _money(r["total_gst"])]
        for r in items
    ]
    return {
        "summary": [("Tax slabs", str(len(rows)))],
        "columns": ["GST rate", "Qty purchased", "Purchase value", "Input GST"],
        "rows": rows,
    }


def rpt_expiration_date(shop, start, end):
    return {
        "summary": [("Expiring items", "0")],
        "columns": ["Product", "SKU", "Batch", "Expiry date", "Stock"],
        "rows": [],
        "note": "Batch expiration dates are not tracked on products yet.",
    }


# --- Stock return ---
def rpt_stock_return_products(shop, start, end):
    moves = (
        _movement_qs(shop, start, end)
        .filter(
            Q(kind=StockMovement.Kind.PURCHASE_RETURN)
            | Q(kind="sale", qty__gt=0)
            | Q(kind="purchase", qty__lt=0)
        )
        .select_related("product")
        .order_by("-id")
    )
    rows = [
        [
            timezone.localtime(m.created_at).strftime("%d %b %Y"),
            m.product.name,
            m.product.sku,
            m.get_kind_display(),
            _qty(abs(m.qty)),
            m.note or "—",
        ]
        for m in moves
    ]
    return {
        "summary": [("Returned entries", str(len(rows)))],
        "columns": ["Date", "Product", "SKU", "Source", "Returned qty", "Note"],
        "rows": rows,
    }


# --- Loss and damage ---
def rpt_loss_damage_products(shop, start, end):
    moves = (
        _movement_qs(shop, start, end)
        .filter(kind="adjustment", qty__lt=0)
        .select_related("product")
        .order_by("-id")
    )
    rows = []
    total_loss = ZERO
    for m in moves:
        lost_qty = abs(m.qty)
        loss_val = (lost_qty * m.product.cost_price).quantize(Decimal("0.01"))
        total_loss += loss_val
        rows.append([
            timezone.localtime(m.created_at).strftime("%d %b %Y"),
            m.product.name,
            m.product.sku,
            _qty(lost_qty),
            _money(m.product.cost_price),
            _money(loss_val),
            m.note or "—",
        ])
    return {
        "summary": [("Adjustments", str(len(rows))), ("Estimated cost value", _money(total_loss))],
        "columns": ["Date", "Product", "SKU", "Qty lost", "Unit cost", "Estimated value", "Note"],
        "rows": rows,
    }


# --- Finance ---
def rpt_transaction_history(shop, start, end):
    entries = []
    for s in _sale_qs(shop, start, end, void=False).select_related("customer"):
        entries.append((
            timezone.localtime(s.created_at).date(),
            s.created_at.timestamp(),
            "Sale",
            s.invoice_no,
            s.customer.name if s.customer else "Walk-in",
            "In",
            s.total,
        ))
    for p in _purchase_qs(shop, start, end).select_related("supplier"):
        entries.append((
            p.date,
            p.created_at.timestamp(),
            "Purchase",
            p.bill_no or f"#{p.pk}",
            p.supplier.name,
            "Out",
            p.total,
        ))
    entries.sort(key=lambda e: (e[0], e[1]), reverse=True)
    rows = [
        [e[0].strftime("%d %b %Y"), e[2], e[3], e[4], e[5], _money(e[6])]
        for e in entries[:300]
    ]
    return {
        "summary": [("Transactions", str(len(rows)))],
        "columns": ["Date", "Type", "Reference", "Party", "Flow", "Amount"],
        "rows": rows,
    }


def rpt_profit_and_loss(shop, start, end):
    sales = _sale_qs(shop, start, end, void=False).aggregate(
        subtotal=Coalesce(Sum("subtotal"), ZERO),
        discount=Coalesce(Sum("discount"), ZERO),
        tax=Coalesce(Sum("tax"), ZERO),
        total=Coalesce(Sum("total"), ZERO),
    )
    cogs_expr = ExpressionWrapper(F("qty") * F("product__cost_price"), output_field=DecimalField())
    cogs = _sale_item_qs(shop, start, end, void=False).aggregate(
        cost=Coalesce(Sum(cogs_expr), ZERO)
    )["cost"]
    purchases = _purchase_qs(shop, start, end).aggregate(total=Coalesce(Sum("total"), ZERO))["total"]

    net_sales_ex_gst = sales["total"] - sales["tax"]
    gross_profit = net_sales_ex_gst - cogs
    margin = ((gross_profit / net_sales_ex_gst) * Decimal("100")).quantize(Decimal("0.01")) if net_sales_ex_gst else ZERO

    rows = [
        ["Gross sales (before discount)", _money(sales["subtotal"])],
        ["Discounts granted", f"-{_money(sales['discount'])}"],
        ["Sales total (incl. GST)", _money(sales["total"])],
        ["Less: GST included", f"-{_money(sales['tax'])}"],
        ["Net revenue (excl. GST)", _money(net_sales_ex_gst)],
        ["Less: Cost of goods sold (COGS)", f"-{_money(cogs)}"],
        ["Gross profit", _money(gross_profit)],
        ["Gross margin %", f"{margin}%"],
        ["Purchases recorded in period", _money(purchases)],
    ]
    return {
        "summary": [
            ("Net revenue", _money(net_sales_ex_gst)),
            ("COGS", _money(cogs)),
            ("Gross profit", _money(gross_profit)),
            ("Margin", f"{margin}%"),
        ],
        "columns": ["Line item", "Amount"],
        "rows": rows,
    }


# --- Stock control ---
def rpt_reorder_list(shop, start, end):
    st = _active_report_store.get()
    products = (
        Product.objects.filter(shop=shop)
        .for_store(st)
        .with_stock(store=st)
        .filter(stock__lte=F("reorder_level"))
        .order_by("stock", "name")
    )
    rows = []
    for p in products:
        suggested = max(Decimal("1"), (p.reorder_level * 2) - p.stock)
        rows.append([
            p.name,
            p.sku,
            _qty(p.stock),
            _qty(p.reorder_level),
            _qty(suggested),
            _money(p.cost_price),
        ])
    return {
        "summary": [("Products to reorder", str(len(rows)))],
        "columns": ["Product", "SKU", "Current stock", "Reorder level", "Suggested qty", "Last cost"],
        "rows": rows,
    }


def rpt_low_stock_warning(shop, start, end):
    st = _active_report_store.get()
    products = (
        Product.objects.filter(shop=shop)
        .for_store(st)
        .with_stock(store=st)
        .filter(stock__lte=F("reorder_level"))
        .order_by("stock", "name")
    )
    rows = [
        [
            p.name,
            p.sku,
            _qty(p.stock),
            _qty(p.reorder_level),
            "Out of stock" if p.stock <= 0 else "Low stock",
        ]
        for p in products
    ]
    out_cnt = sum(1 for p in products if p.stock <= 0)
    return {
        "summary": [("Warnings", str(len(rows))), ("Out of stock", str(out_cnt))],
        "columns": ["Product", "SKU", "Stock", "Reorder level", "Status"],
        "rows": rows,
    }


REPORT_GROUPS = [
    ("Product list", "package", [
        ("product-list", "Product list", rpt_product_list),
    ]),
    ("Customers", "users", [
        ("customers", "Customers", rpt_customers),
        ("customer-invoices", "Invoice list", rpt_customer_invoices),
        ("customer-items", "Item list", rpt_customer_items),
    ]),
    ("Sales", "shopping-cart", [
        ("daily-sales", "Daily sales", rpt_daily_sales),
        ("sales-by-product", "Sales by product", rpt_sales_by_product),
        ("sales-by-payment", "Sales by payment type", rpt_sales_by_payment),
        ("bill-wise-gst", "Bill-wise sales with GST", rpt_bill_wise_gst),
        ("gst-summary", "GST summary by rate", rpt_gst_summary),
        ("sales-returns", "Sales returns", rpt_sales_returns),
        ("voided-items", "Voided items", rpt_voided_items),
        ("collected-credit", "Collected credit payments", rpt_collected_credit),
        ("discounts-granted", "Discounts granted", rpt_discounts_granted),
        ("items-discounts", "Items discounts", rpt_items_discounts),
        ("stock-movement", "Stock movement", rpt_stock_movement),
    ]),
    ("Purchase", "clipboard-list", [
        ("purchase-products", "Products", rpt_purchase_products),
        ("purchase-suppliers", "Suppliers", rpt_purchase_suppliers),
        ("purchase-payment-types", "Payment types", rpt_purchase_payment_types),
        ("purchase-payment-by-supplier", "Payment types by supplier", rpt_purchase_payment_by_supplier),
        ("unpaid-purchase", "Unpaid purchase", rpt_unpaid_purchase),
        ("purchase-discounts", "Purchase discounts", rpt_purchase_discounts),
        ("purchased-items-discounts", "Purchased items discounts", rpt_purchased_items_discounts),
        ("purchase-invoices", "Purchase invoice list", rpt_purchase_invoices),
        ("purchase-tax-rates", "Tax rates", rpt_purchase_tax_rates),
        ("expiration-date", "Expiration date", rpt_expiration_date),
    ]),
    ("Stock return", "undo-2", [
        ("stock-return-products", "Products", rpt_stock_return_products),
    ]),
    ("Loss and damage", "alert-octagon", [
        ("loss-damage-products", "Products", rpt_loss_damage_products),
    ]),
    ("Finance", "wallet", [
        ("transaction-history", "Transaction history", rpt_transaction_history),
        ("profit-and-loss", "Profit and loss", rpt_profit_and_loss),
    ]),
    ("Stock control", "boxes", [
        ("reorder-list", "Reorder product list", rpt_reorder_list),
        ("low-stock-warning", "Low stock warning", rpt_low_stock_warning),
    ]),
]

REPORTS_BY_SLUG = {
    slug: {"slug": slug, "title": title, "category": category, "builder": builder}
    for category, _icon, items in REPORT_GROUPS
    for slug, title, builder in items
}
