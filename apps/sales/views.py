from decimal import Decimal, InvalidOperation
import json
import logging
from urllib.parse import quote

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.core.mail import send_mail
from django.core.validators import validate_email
from django.db.models import Q
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from apps.catalog.barcode import code128b_svg
from apps.catalog.models import Product
from apps.catalog.views import require_shop
from apps.gst.exports import build_gst_invoice_pdf
from apps.gst.services import amount_in_words_inr
from apps.parties.models import Customer
from apps.settings_app.doc_services import (
    build_whatsapp_share_url,
    get_effective_doc_config,
    render_sale_whatsapp_message,
    send_whatsapp_cloud_message,
)
from apps.settings_app.models import StoreSettings
from apps.tenants.models import Store
from .models import Sale
from .services import SaleError, create_sale, void_sale

logger = logging.getLogger(__name__)


def _stock_warnings(sale):
    product_ids = [item.product_id for item in sale.items.all()]
    warnings = []
    if product_ids and not sale.is_void:
        store = sale.store or Store.for_shop(sale.shop)
        for p in Product.objects.filter(pk__in=product_ids).with_stock(store=store).order_by("name"):
            if p.stock <= p.reorder_level:
                stock_display = f"{p.stock.normalize():f}".rstrip("0").rstrip(".") or "0"
                warnings.append(f"{p.name}: stock is now {stock_display}. Please check the count.")
    return warnings


def _serialize_sale(sale, received, change, request=None):
    change_str = f"{change:.2f}"
    detail_url = reverse("sale_detail", args=[sale.pk])
    if change > 0:
        detail_url = f"{detail_url}?change={quote(change_str)}"

    payments = [{"mode": p.mode, "amount": f"{p.amount:.2f}"} for p in sale.payments.all()]
    payment_method = " + ".join(p["mode"].upper() for p in payments) if payments else ("CREDIT" if sale.due_amount > 0 else "CASH")
    if sale.due_amount > 0 and payments:
        payment_method = f"{payment_method} + CREDIT"
    if change > 0 and "CASH" not in payment_method:
        payment_method = f"CASH + {payment_method}"

    store = sale.store or Store.for_shop(sale.shop)
    cfg = StoreSettings.for_store(store)
    doc_cfg = get_effective_doc_config(sale.shop, store)
    rcpt = doc_cfg["receipt"]
    ident = doc_cfg["identity"]
    wa_text, wa_url, wa_tpl = render_sale_whatsapp_message(
        sale, category="sales_bill", store=store, fallback_text=_sale_receipt_text(sale),
        request=request, received=received, change=change,
    )

    return {
        "id": sale.pk,
        "invoice_no": sale.invoice_no,
        "created_at": timezone.localtime(sale.created_at).strftime("%d %b %Y, %I:%M %p"),
        "detail_url": detail_url,
        "cashier": sale.user.get_full_name() or sale.user.username,
        "barcode_svg": code128b_svg(sale.invoice_no, height=42, bar_width=1) if rcpt["show_barcode"] else "",
        "shop": {
            "name": ident["business_name"],
            "branch": ident["branch_label"],
            "phone": ident["phone"],
            "email": ident["email"],
            "gst_no": ident["gstin"],
            "address": ident["address"],
            "website": ident["website"],
            "logo_url": ident["logo_url"],
        },
        "receipt_cfg": {
            "width": rcpt["width"],
            "font_size": rcpt["font_size"],
            "business_name_size": rcpt["business_name_size"],
            "header_align": rcpt["header_align"],
            "footer_align": rcpt["footer_align"],
            "line_spacing": rcpt["line_spacing"],
            "border_style": rcpt["border_style"],
            "bold_totals": rcpt["bold_totals"],
            "logo_size": doc_cfg["branding"]["logo_size"],
            "font_family": doc_cfg["branding"]["font_family"],
            "show_logo": rcpt["show_logo"],
            "show_name": rcpt["show_name"],
            "show_branch": rcpt["show_branch"],
            "show_address": rcpt["show_address"],
            "show_phone": rcpt["show_contact"],
            "show_gstin": rcpt["show_gstin"],
            "header": rcpt["header_text"],
            "footer": rcpt["footer_text"],
            "thank_you": rcpt["thank_you_message"],
            "show_cashier": rcpt["show_cashier"],
            "show_customer": rcpt["show_customer_name"],
            "show_customer_phone": rcpt["show_customer_phone"],
            "show_invoice_no": rcpt["show_invoice_no"],
            "show_datetime": rcpt["show_datetime"],
            "show_sku": rcpt["show_sku"],
            "show_hsn": rcpt["show_hsn"],
            "show_qty": rcpt["show_qty"],
            "show_unit_price": rcpt["show_unit_price"],
            "show_subtotal": rcpt["show_subtotal"],
            "show_grand_total": rcpt["show_grand_total"],
            "show_discount": rcpt["show_discount"],
            "show_tax": rcpt["show_tax_breakdown"],
            "show_cgst_sgst_igst": rcpt["show_cgst_sgst_igst"],
            "show_payment": rcpt["show_amount_received"],
            "show_payment_method": rcpt["show_payment_method"],
            "show_change": rcpt["show_change"],
            "show_previous_balance": rcpt["show_previous_balance"],
            "show_loyalty_points": rcpt["show_loyalty_points"],
        },
        "whatsapp_url": wa_url,
        "whatsapp_send_url": reverse("sale_whatsapp_send", args=[sale.pk]),
        "whatsapp_mode": doc_cfg.get("wa_delivery_mode", "web_direct"),
        "whatsapp_cloud_ready": bool(doc_cfg.get("wa_cloud_ready")),
        "whatsapp_text": wa_text,
        "whatsapp_auto_prompt": bool(wa_tpl.get("trigger_mode") in ("auto_prompt", "both")),
        "customer": {
            "id": sale.customer.pk,
            "name": sale.customer.name,
            "phone": sale.customer.phone,
            "email": sale.customer.email,
            "credit_balance": f"{sale.customer.credit_balance:.2f}",
            "loyalty_points": sale.customer.loyalty_points,
        } if sale.customer else None,
        "items": [
            {
                "name": item.product.name,
                "sku": item.product.sku,
                "hsn": item.hsn_code or item.product.hsn_code,
                "barcode": item.product.barcode,
                "qty": f"{item.qty.normalize():f}".rstrip("0").rstrip(".") or "0",
                "unit_price": f"{item.price:.2f}",
                "discount": f"{item.discount_amount:.2f}",
                "gst_rate": f"{item.gst_rate:.2f}",
                "line_total": f"{item.line_total:.2f}",
            }
            for item in sale.items.all()
        ],
        "subtotal": f"{sale.subtotal:.2f}",
        "discount": f"{sale.discount:.2f}",
        "taxable_amount": f"{sale.taxable_amount:.2f}",
        "cgst": f"{sale.cgst_amount:.2f}",
        "sgst": f"{sale.sgst_amount:.2f}",
        "igst": f"{sale.igst_amount:.2f}",
        "utgst": f"{sale.utgst_amount:.2f}",
        "cess": f"{sale.cess_amount:.2f}",
        "tax": f"{sale.tax:.2f}",
        "total": f"{sale.total:.2f}",
        "place_of_supply": sale.place_of_supply,
        "supply_type": sale.supply_type,
        "invoice_type": sale.invoice_type,
        "supplier_gstin": sale.supplier_gstin_snapshot,
        "customer_gstin": sale.customer_gstin_snapshot,
        "amount_in_words": amount_in_words_inr(sale.total),
        "pdf_url": reverse("sale_invoice_pdf", args=[sale.pk]),
        "paid_amount": f"{sale.paid_amount:.2f}",
        "due_amount": f"{sale.due_amount:.2f}",
        "loyalty_discount": f"{sale.loyalty_discount:.2f}",
        "loyalty_points_earned": sale.loyalty_points_earned,
        "loyalty_points_redeemed": sale.loyalty_points_redeemed,
        "amount_received": f"{received:.2f}",
        "change_returned": change_str,
        "payment_method": payment_method,
        "payments": payments,
        "stock_warnings": _stock_warnings(sale),
    }


@login_required
@require_POST
def checkout(request):
    require_shop(request, module="sales")
    try:
        payload = json.loads(request.body)
        sale = create_sale(request.shop, request.user, payload, store=getattr(request, "active_store", None))
        received = getattr(sale, "_received", sale.total)
        change = getattr(sale, "_change", Decimal("0.00"))
        sale = (
            Sale.objects.select_related("customer", "shop", "user")
            .prefetch_related("items__product", "payments")
            .get(pk=sale.pk)
        )
        return JsonResponse(_serialize_sale(sale, received, change, request=request))
    except SaleError as e:
        return JsonResponse({"error": str(e)}, status=400)
    except (KeyError, TypeError, ValueError, ValidationError):
        return JsonResponse({"error": "Invalid bill data."}, status=400)
    except Exception:
        logger.exception("Unexpected error during checkout")
        return JsonResponse({"error": "Server error while completing sale. Please try again."}, status=500)


@login_required
def sale_list(request):
    require_shop(request, module="sales")
    store = getattr(request, "active_store", None) or Store.for_shop(request.shop)
    sales = Sale.objects.filter(Store.scoped_q(store), shop=request.shop).order_by("-id")[:100]
    return render(request, "sales/list.html", {"sales": sales})


def _sale_receipt_text(sale):
    store = sale.store or Store.for_shop(sale.shop)
    lines = [f"{store.name or sale.shop.name}", f"Invoice: {sale.invoice_no}"]
    if sale.customer:
        lines.append(f"Customer: {sale.customer.name}")
    lines.append("-" * 24)
    for item in sale.items.all():
        qty = f"{item.qty:g}"
        lines.append(f"{item.product.name} ({qty} x ₹{item.price}) = ₹{item.line_total}")
    lines.append("-" * 24)
    lines.append(f"Subtotal: ₹{sale.subtotal}")
    if sale.discount:
        lines.append(f"Discount: -₹{sale.discount}")
    lines.append(f"GST (incl.): ₹{sale.tax}")
    lines.append(f"Total: ₹{sale.total}")
    if sale.note:
        lines.append(f"Note: {sale.note}")
    lines.append("Thank you for shopping with us!")
    return "\n".join(lines)


def _detail_redirect(pk, request, **extra):
    url = reverse("sale_detail", args=[pk])
    params = []
    change = request.POST.get("change") or request.GET.get("change")
    if change:
        params.append(f"change={quote(change)}")
    for key, val in extra.items():
        if val:
            params.append(f"{key}={quote(str(val))}")
    return redirect(f"{url}?{'&'.join(params)}" if params else url)


@login_required
def sale_detail(request, pk):
    require_shop(request, module="sales")
    sale = get_object_or_404(
        Sale.objects.select_related("customer", "user", "shop")
        .prefetch_related("items__product", "payments"),
        pk=pk,
        shop=request.shop,
    )
    try:
        raw_change = request.GET.get("change", "0")
        change_val = max(Decimal("0.00"), Decimal(raw_change).quantize(Decimal("0.01")))
    except (InvalidOperation, TypeError):
        change_val = Decimal("0.00")

    stock_warnings = _stock_warnings(sale)

    paid_total = sum((p.amount for p in sale.payments.all()), Decimal("0.00"))
    store = sale.store or Store.for_shop(sale.shop)
    cfg = StoreSettings.for_store(store)
    doc_cfg = get_effective_doc_config(sale.shop, store)
    wa_bill_text, whatsapp_url, _ = render_sale_whatsapp_message(
        sale, category="sales_bill", store=store, fallback_text=_sale_receipt_text(sale),
        request=request, received=(paid_total if paid_total > 0 else None), change=change_val if "change" in request.GET else None,
    )
    wa_invoice_text, whatsapp_invoice_url, _ = render_sale_whatsapp_message(
        sale, category="invoice_share", store=store, fallback_text=wa_bill_text, request=request
    )

    return render(
        request,
        "sales/detail.html",
        {
            "sale": sale,
            "sale_store": store,
            "store_cfg": cfg,
            "doc_custom": doc_cfg,
            "barcode_svg": code128b_svg(sale.invoice_no, height=44, bar_width=1) if doc_cfg["receipt"]["show_barcode"] else "",
            "change_display": f"{change_val:.2f}",
            "paid_total": f"{paid_total:.2f}",
            "amount_in_words": amount_in_words_inr(sale.total),
            "stock_warnings": stock_warnings,
            "whatsapp_url": whatsapp_url,
            "whatsapp_invoice_url": whatsapp_invoice_url,
            "whatsapp_bill_text": wa_bill_text,
            "whatsapp_invoice_text": wa_invoice_text,
            "wa_delivery_mode": doc_cfg.get("wa_delivery_mode", "web_direct"),
            "wa_cloud_ready": bool(doc_cfg.get("wa_cloud_ready")),
            "emailed": request.GET.get("emailed") == "1",
            "email_error": request.GET.get("email_error", ""),
        },
    )


@login_required
def sale_invoice_pdf(request, pk):
    require_shop(request, module="sales")
    sale = get_object_or_404(
        Sale.objects.select_related("customer", "shop", "store", "user").prefetch_related("items__product"),
        pk=pk,
        shop=request.shop,
    )
    store = sale.store or Store.for_shop(sale.shop)
    cfg = StoreSettings.for_store(store)
    doc_custom = get_effective_doc_config(sale.shop, store)
    pdf_bytes = build_gst_invoice_pdf(sale, store, cfg, doc_custom=doc_custom)
    resp = HttpResponse(pdf_bytes, content_type="application/pdf")
    resp["Content-Disposition"] = f'attachment; filename="tax-invoice-{sale.invoice_no}.pdf"'
    return resp


@login_required
@require_POST
def sale_note(request, pk):
    require_shop(request, module="sales")
    sale = get_object_or_404(Sale, pk=pk, shop=request.shop)
    sale.note = request.POST.get("note", "").strip()
    sale.save(update_fields=["note"])
    return _detail_redirect(pk, request)


@login_required
@require_POST
def sale_email(request, pk):
    require_shop(request, module="sales")
    sale = get_object_or_404(
        Sale.objects.select_related("customer", "shop").prefetch_related("items__product"),
        pk=pk,
        shop=request.shop,
    )
    recipient = (request.POST.get("email") or (sale.customer.email if sale.customer else "")).strip()
    try:
        validate_email(recipient)
    except ValidationError:
        return _detail_redirect(pk, request, email_error="Please enter a valid customer email address.")

    send_mail(
        subject=f"Receipt {sale.invoice_no} · {sale.shop.name}",
        message=_sale_receipt_text(sale),
        from_email=getattr(settings, "DEFAULT_FROM_EMAIL", "no-reply@ahpos.local"),
        recipient_list=[recipient],
        fail_silently=False,
    )
    return _detail_redirect(pk, request, emailed="1")


@login_required
@require_POST
def sale_whatsapp_send(request, pk):
    require_shop(request, module="sales")
    sale = get_object_or_404(
        Sale.objects.select_related("customer", "user", "shop", "store")
        .prefetch_related("items__product", "payments"),
        pk=pk,
        shop=request.shop,
    )
    try:
        body = json.loads(request.body or "{}")
    except ValueError:
        body = {}

    phone = (body.get("phone") or (sale.customer.phone if sale.customer else "") or "").strip()
    digits = "".join(ch for ch in phone if ch.isdigit())
    if len(digits) < 10:
        return JsonResponse({"error": "Please enter a valid 10-digit WhatsApp mobile number."}, status=400)

    kind = body.get("kind", "bill")
    category = "invoice_share" if kind == "invoice" else "sales_bill"
    store = sale.store or Store.for_shop(sale.shop)
    doc_cfg = get_effective_doc_config(sale.shop, store)
    msg_text, _, _ = render_sale_whatsapp_message(
        sale, category=category, store=store, fallback_text=_sale_receipt_text(sale), request=request
    )
    mode = doc_cfg.get("wa_delivery_mode", "web_direct")
    fallback_url = build_whatsapp_share_url(digits, msg_text, mode=("web_direct" if mode == "cloud_api" else mode))

    if doc_cfg.get("wa_cloud_ready"):
        ok, info = send_whatsapp_cloud_message(request.shop, digits, msg_text)
        if ok:
            return JsonResponse({"sent": True, "mode": "cloud_api", "message": f"WhatsApp bill sent directly to +{digits if len(digits) > 10 else '91' + digits}!", "message_id": info})
        return JsonResponse({"sent": False, "error": info, "fallback_url": fallback_url}, status=502)

    return JsonResponse({"sent": False, "mode": mode, "url": fallback_url})


@login_required
@require_POST
def sale_void(request, pk):
    require_shop(request, manage=True, module="sales")
    get_object_or_404(Sale, pk=pk, shop=request.shop)
    try:
        void_sale(request.shop, pk, user=request.user)
    except SaleError:
        pass
    return redirect("sale_detail", pk=pk)

_PAYMENT_META = {
    "cash": {"label": "Cash", "icon": "banknote", "css": "border-emerald-200 bg-emerald-50/70 text-emerald-800 hover:border-emerald-400 hover:text-emerald-900"},
    "upi": {"label": "UPI", "icon": "smartphone", "css": "border-sky-200 bg-sky-50/70 text-sky-800 hover:border-sky-400 hover:text-sky-900"},
    "card": {"label": "Card", "icon": "credit-card", "css": "border-slate-200 bg-slate-50/70"},
    "cheque": {"label": "Cheque", "icon": "scroll-text", "css": "border-violet-200 bg-violet-50/60 text-violet-800 hover:border-violet-400 hover:text-violet-900"},
    "bank_transfer": {"label": "Bank Transfer", "icon": "landmark", "css": "border-indigo-200 bg-indigo-50/60 text-indigo-800 hover:border-indigo-400"},
    "wallet": {"label": "Wallet", "icon": "wallet", "css": "border-amber-200 bg-amber-50/70 text-amber-800 hover:border-amber-400"},
    "credit": {"label": "Credit / Due", "icon": "book-open", "css": "border-rose-200 bg-rose-50/60 text-rose-800 hover:border-rose-400"},
    "other": {"label": "Other", "icon": "circle-dollar-sign", "css": "border-slate-200 bg-slate-50/70"},
}


@login_required
def pos(request):
    require_shop(request, module="sales")
    store = getattr(request, "active_store", None) or Store.for_shop(request.shop)
    customers = Customer.objects.filter(Store.scoped_q(store), shop=request.shop).order_by("name")
    cfg = getattr(request, "store_settings", None) or StoreSettings.for_store(store)
    from apps.cash.services import active_shift_for_checkout, calculate_shift_summary
    active_shift = active_shift_for_checkout(request.shop, store, request.user)
    shift_summary = calculate_shift_summary(active_shift) if active_shift else None

    enabled_modes = [
        {"key": m, **_PAYMENT_META.get(m, {"label": m.replace("_", " ").title(), "icon": "wallet", "css": ""})}
        for m in cfg.enabled_payment_modes()
    ]
    grid_qs = (
        Product.objects.filter(shop=request.shop)
        .active_only()
        .for_store(store)
        .with_stock(store=store)
        .select_related("category")
        .order_by("name")[:48]
    )
    grid_products = [
        {
            "id": p.pk,
            "name": p.name,
            "sku": p.sku,
            "category": p.category.name if p.category else "General",
            "price": float(p.sell_price),
            "mrp": float(p.mrp) if p.mrp is not None else None,
            "discount_pct": float(p.discount_pct or 0),
            "gst": float(p.gst_rate),
            "stock": float(p.stock),
            "image_url": p.image.url if p.image else "",
        }
        for p in grid_qs
    ]
    grid_categories = sorted({p["category"] for p in grid_products})

    return render(
        request,
        "sales/pos.html",
        {
            "customers": customers,
            "active_store": store,
            "store_cfg": cfg,
            "active_shift": active_shift,
            "shift_summary": shift_summary,
            "enabled_modes": enabled_modes,
            "enabled_modes_json": json.dumps([{"key": m["key"], "label": m["label"]} for m in enabled_modes]),
            "grid_products_json": json.dumps(grid_products),
            "grid_categories": grid_categories,
            "doc_custom_json": json.dumps(get_effective_doc_config(request.shop, store)),
        },
    )


@login_required
def pos_lookup(request):
    require_shop(request, module="sales")
    q = request.GET.get("q", "").strip()
    store = getattr(request, "active_store", None) or Store.for_shop(request.shop)
    found = Product.objects.filter(shop=request.shop).active_only().for_store(store).with_stock(store=store).select_related("category")
    exact = found.filter(Q(barcode=q) | Q(sku__iexact=q)) if q else found.none()
    if exact.exists():
        found = exact
    elif q:
        found = found.filter(name__icontains=q)
    return JsonResponse({"products": [
        {"id": p.pk, "name": p.name, "sku": p.sku, "price": float(p.sell_price),
         "mrp": float(p.mrp) if p.mrp is not None else None,
         "discount_pct": float(p.discount_pct or 0),
         "gst": float(p.gst_rate), "stock": float(p.stock),
         "image_url": p.image.url if p.image else "",
         "category": p.category.name if p.category else "General"}
        for p in found.order_by("name")[:12]]})