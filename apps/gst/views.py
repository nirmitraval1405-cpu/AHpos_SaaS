import csv
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP
from io import StringIO
import json

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db.models import Q
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from apps.catalog.models import Product
from apps.purchases.models import Purchase
from apps.sales.models import Sale
from apps.settings_app.models import StoreSettings
from apps.settings_app.permissions import require_module
from apps.settings_app.store_forms import TaxGstForm
from apps.tenants.models import Store
from .exports import build_gst_report_csv, build_gst_report_pdf, build_gst_report_xlsx
from .forms import GSTRegistrationForm, GSTTaxRateForm, HSNCodeForm, ManualNoteForm, SalesReturnHeaderForm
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
    ZERO,
)
from .services import (
    GSTError,
    GST_REPORTS,
    GST_REPORTS_BY_SLUG,
    _next_credit_note_no,
    _next_debit_note_no,
    build_gst_dashboard,
    build_gst_report,
    classify_purchase_itc,
    create_sales_return,
    seed_default_tax_rates,
)


def _active_store(request):
    return getattr(request, "active_store", None) or Store.for_shop(request.shop)


def _parse_period(request) -> tuple[date, date, str, str]:
    today = timezone.localdate()
    preset = request.GET.get("range", "month")
    raw_from = (request.GET.get("from") or "").strip()
    raw_to = (request.GET.get("to") or "").strip()

    if preset == "today":
        return today, today, "today", "Today"
    if preset == "week":
        return today - timedelta(days=today.weekday()), today, "week", "This Week"
    if preset == "prev_month":
        first_this = today.replace(day=1)
        last_prev = first_this - timedelta(days=1)
        return last_prev.replace(day=1), last_prev, "prev_month", "Previous Month"
    if preset == "fy":
        start_y = today.year if today.month >= 4 else today.year - 1
        return date(start_y, 4, 1), today, "fy", f"FY {start_y % 100:02d}-{(start_y + 1) % 100:02d}"
    if preset == "custom" and (raw_from or raw_to):
        try:
            s = date.fromisoformat(raw_from) if raw_from else today.replace(day=1)
            e = date.fromisoformat(raw_to) if raw_to else today
            s, e = min(s, e), max(s, e)
            return s, e, "custom", f"{s:%d %b %Y} – {e:%d %b %Y}"
        except ValueError:
            pass
    return today.replace(day=1), today, "month", "This Month"


@login_required
def gst_dashboard(request):
    require_module(request, "gst_view")
    store = _active_store(request)
    start, end, preset, label = _parse_period(request)
    dash = build_gst_dashboard(request.shop, start, end, store=store)
    cfg = StoreSettings.for_store(store)
    return render(
        request,
        "gst/dashboard.html",
        {
            "active_gst_tab": "overview",
            "dash": dash,
            "start": start,
            "end": end,
            "preset": preset,
            "period_label": label,
            "store_cfg": cfg,
            "active_store": store,
        },
    )


@login_required
def gst_settings(request):
    require_module(request, "gst_manage")
    store = _active_store(request)
    cfg = StoreSettings.for_store(store)
    tax_form = TaxGstForm(request.POST or None, instance=cfg, prefix="tax")
    reg_form = GSTRegistrationForm(request.POST or None, prefix="reg")

    if request.method == "POST":
        form_kind = request.POST.get("form_kind")
        if form_kind == "store_tax" and tax_form.is_valid():
            tax_form.save()
            GSTAuditLog.objects.create(
                shop=request.shop, user=request.user, action="settings.tax_update",
                target_type="StoreSettings", target_id=str(cfg.pk),
                note=f"Updated GST config for {store.name}",
            )
            messages.success(request, "Store GST settings saved.")
            return redirect("gst:settings")
        elif form_kind == "add_registration" and reg_form.is_valid():
            reg = reg_form.save(commit=False)
            reg.shop = request.shop
            reg.store = store if request.POST.get("scope") == "branch" else None
            if reg.is_default:
                GSTRegistration.objects.filter(shop=request.shop, is_default=True).update(is_default=False)
            reg.save()
            GSTAuditLog.objects.create(
                shop=request.shop, user=request.user, action="registration.add",
                target_type="GSTRegistration", target_id=str(reg.pk),
                details={"gstin": reg.gstin, "type": reg.registration_type},
            )
            messages.success(request, f"GST registration '{reg.trade_name or reg.legal_name}' saved.")
            return redirect("gst:settings")

    registrations = GSTRegistration.objects.filter(shop=request.shop).select_related("store")
    return render(
        request,
        "gst/settings.html",
        {
            "active_gst_tab": "settings",
            "tax_form": tax_form,
            "reg_form": reg_form,
            "registrations": registrations,
            "store": store,
            "store_cfg": cfg,
        },
    )


@login_required
@require_POST
def gst_registration_toggle(request, pk):
    require_module(request, "gst_manage")
    reg = get_object_or_404(GSTRegistration, shop=request.shop, pk=pk)
    action = request.POST.get("action")
    if action == "make_default":
        GSTRegistration.objects.filter(shop=request.shop).update(is_default=False)
        reg.is_default = True
        reg.is_active = True
        reg.save(update_fields=["is_default", "is_active"])
    else:
        reg.is_active = not reg.is_active
        reg.save(update_fields=["is_active"])
    messages.success(request, f"Updated registration {reg.gstin or reg.legal_name}.")
    return redirect("gst:settings")


@login_required
def gstin_validate_api(request):
    require_module(request, "gst_view")
    gstin = (request.GET.get("gstin") or "").strip().upper()
    ok, info = validate_gstin(gstin)
    return JsonResponse({"valid": ok, **info})


@login_required
def gst_rates(request):
    require_module(request, "gst_manage")
    seed_default_tax_rates(request.shop)
    edit_id = request.GET.get("edit")
    inst = get_object_or_404(GSTTaxRate, shop=request.shop, pk=edit_id) if edit_id else None
    form = GSTTaxRateForm(request.POST or None, instance=inst)
    if request.method == "POST" and form.is_valid():
        obj = form.save(commit=False)
        obj.shop = request.shop
        obj.save()
        GSTAuditLog.objects.create(
            shop=request.shop, user=request.user, action="tax_rate.save",
            target_type="GSTTaxRate", target_id=str(obj.pk),
            details={"name": obj.name, "igst": str(obj.igst_rate), "cess": str(obj.cess_rate)},
        )
        messages.success(request, f"Tax rate '{obj.name}' saved.")
        return redirect("gst:rates")
    rates = GSTTaxRate.objects.filter(shop=request.shop)
    return render(
        request,
        "gst/rates.html",
        {"active_gst_tab": "rates", "form": form, "rates": rates, "editing": inst},
    )


@login_required
@require_POST
def gst_rate_toggle(request, pk):
    require_module(request, "gst_manage")
    rate = get_object_or_404(GSTTaxRate, shop=request.shop, pk=pk)
    rate.is_active = not rate.is_active
    rate.save(update_fields=["is_active"])
    messages.success(request, f"Tax rate '{rate.name}' {'activated' if rate.is_active else 'deactivated'}.")
    return redirect("gst:rates")


@login_required
def hsn_management(request):
    require_module(request, "gst_manage")
    edit_id = request.GET.get("edit")
    inst = get_object_or_404(HSNCode, shop=request.shop, pk=edit_id) if edit_id else None
    form = HSNCodeForm(request.POST or None, instance=inst)
    if request.method == "POST" and form.is_valid():
        obj = form.save(commit=False)
        obj.shop = request.shop
        obj.save()
        messages.success(request, f"{obj.kind} code '{obj.code}' saved.")
        return redirect("gst:hsn")
    q = (request.GET.get("q") or "").strip()
    codes = HSNCode.objects.filter(shop=request.shop)
    if q:
        codes = codes.filter(Q(code__icontains=q) | Q(description__icontains=q))
    return render(
        request,
        "gst/hsn.html",
        {"active_gst_tab": "hsn", "form": form, "codes": codes, "editing": inst, "q": q},
    )


@login_required
def product_gst_csv_export(request):
    require_module(request, "gst_view")
    store = _active_store(request)
    resp = HttpResponse(content_type="text/csv; charset=utf-8")
    resp["Content-Disposition"] = 'attachment; filename="product-gst-config.csv"'
    w = csv.writer(resp)
    w.writerow(["SKU", "Product Name", "HSN Code", "Unit", "Tax Category", "GST %", "Cess %", "Tax Inclusive Override"])
    for p in Product.objects.filter(shop=request.shop).for_store(store).order_by("name"):
        w.writerow([
            p.sku, p.name, p.hsn_code, p.unit, p.tax_category, f"{p.gst_rate:.2f}", f"{p.cess_rate:.2f}",
            "" if p.tax_inclusive is None else ("yes" if p.tax_inclusive else "no"),
        ])
    return resp


@login_required
@require_POST
def product_gst_csv_import(request):
    require_module(request, "gst_manage")
    f = request.FILES.get("csv_file")
    if not f:
        messages.error(request, "Select a CSV file to import.")
        return redirect("gst:hsn")
    try:
        content = f.read().decode("utf-8-sig")
        reader = csv.DictReader(StringIO(content))
        updated = 0
        for row in reader:
            sku = (row.get("SKU") or row.get("sku") or "").strip()
            if not sku:
                continue
            p = Product.objects.filter(shop=request.shop, sku__iexact=sku).first()
            if not p:
                continue
            hsn = (row.get("HSN Code") or row.get("hsn_code") or "").strip()[:20]
            gst_raw = (row.get("GST %") or row.get("gst_rate") or "").strip()
            cess_raw = (row.get("Cess %") or row.get("cess_rate") or "0").strip()
            cat = (row.get("Tax Category") or row.get("tax_category") or p.tax_category).strip()
            p.hsn_code = hsn or p.hsn_code
            if gst_raw:
                p.gst_rate = Decimal(gst_raw).quantize(Decimal("0.01"))
            if cess_raw:
                p.cess_rate = Decimal(cess_raw).quantize(Decimal("0.01"))
            if cat in ("taxable", "exempt", "nil_rated", "non_gst"):
                p.tax_category = cat
                p.is_exempt = cat == "exempt"
            p.save(update_fields=["hsn_code", "gst_rate", "cess_rate", "tax_category", "is_exempt"])
            updated += 1
        messages.success(request, f"Updated GST & HSN configuration for {updated} product(s).")
    except Exception as exc:
        messages.error(request, f"Failed to import CSV: {exc}")
    return redirect("gst:hsn")


@login_required
def gst_sales_register(request):
    require_module(request, "gst_view")
    store = _active_store(request)
    start, end, preset, label = _parse_period(request)
    qs = (
        Sale.objects.filter(Store.scoped_q(store), shop=request.shop, is_void=False, created_at__date__range=(start, end))
        .select_related("customer")
        .order_by("-created_at", "-id")
    )
    q = (request.GET.get("q") or "").strip()
    if q:
        qs = qs.filter(Q(invoice_no__icontains=q) | Q(customer__name__icontains=q) | Q(customer_gstin_snapshot__icontains=q))
    inv_type = (request.GET.get("type") or "").strip()
    if inv_type in ("b2b", "b2c"):
        qs = qs.filter(invoice_type=inv_type)
    page_obj = Paginator(qs, 25).get_page(request.GET.get("page"))
    return render(
        request,
        "gst/sales_register.html",
        {
            "active_gst_tab": "sales",
            "page_obj": page_obj,
            "start": start, "end": end, "preset": preset, "period_label": label,
            "q": q, "inv_type": inv_type,
        },
    )


@login_required
def gst_purchase_register(request):
    require_module(request, "gst_view")
    store = _active_store(request)
    start, end, preset, label = _parse_period(request)
    qs = (
        Purchase.objects.filter(Store.scoped_q(store), shop=request.shop, status=Purchase.Status.POSTED, date__range=(start, end))
        .select_related("supplier")
        .order_by("-date", "-id")
    )
    q = (request.GET.get("q") or "").strip()
    if q:
        qs = qs.filter(Q(bill_no__icontains=q) | Q(supplier__name__icontains=q) | Q(supplier_gstin__icontains=q))
    itc_f = (request.GET.get("itc") or "").strip()
    if itc_f in dict(Purchase.ITCStatus.choices):
        qs = qs.filter(itc_status=itc_f)
    page_obj = Paginator(qs, 25).get_page(request.GET.get("page"))
    return render(
        request,
        "gst/purchase_register.html",
        {
            "active_gst_tab": "purchases",
            "page_obj": page_obj,
            "start": start, "end": end, "preset": preset, "period_label": label,
            "q": q, "itc_f": itc_f,
            "itc_choices": Purchase.ITCStatus.choices,
        },
    )


@login_required
def itc_management(request):
    require_module(request, "gst_itc")
    store = _active_store(request)
    start, end, preset, label = _parse_period(request)
    dash = build_gst_dashboard(request.shop, start, end, store=store)
    qs = (
        Purchase.objects.filter(Store.scoped_q(store), shop=request.shop, status=Purchase.Status.POSTED, date__range=(start, end))
        .select_related("supplier")
        .order_by("-date", "-id")
    )
    itc_f = (request.GET.get("itc") or "").strip()
    if itc_f in dict(Purchase.ITCStatus.choices):
        qs = qs.filter(itc_status=itc_f)
    adjustments = ITCAdjustment.objects.filter(shop=request.shop).select_related("purchase", "adjusted_by")[:15]
    return render(
        request,
        "gst/itc.html",
        {
            "active_gst_tab": "itc",
            "dash": dash,
            "purchases": qs[:50],
            "adjustments": adjustments,
            "itc_choices": Purchase.ITCStatus.choices,
            "start": start, "end": end, "preset": preset, "period_label": label, "itc_f": itc_f,
        },
    )


@login_required
@require_POST
def itc_classify_action(request, pk):
    require_module(request, "gst_itc")
    new_status = (request.POST.get("itc_status") or "").strip()
    reason = (request.POST.get("reason") or "").strip()
    try:
        p = classify_purchase_itc(request.shop, pk, new_status, request.user, reason=reason)
        messages.success(request, f"Bill {p.bill_no} ITC marked as {p.get_itc_status_display()}.")
    except GSTError as exc:
        messages.error(request, str(exc))
    return redirect("gst:itc")


@login_required
def gst_reports_index(request):
    require_module(request, "gst_returns")
    start, end, preset, label = _parse_period(request)
    return render(
        request,
        "gst/reports_index.html",
        {
            "active_gst_tab": "reports",
            "reports": GST_REPORTS,
            "start": start, "end": end, "preset": preset, "period_label": label,
        },
    )


@login_required
def gst_report_detail(request, slug):
    require_module(request, "gst_returns")
    if slug not in GST_REPORTS_BY_SLUG:
        messages.error(request, "Unknown GST report.")
        return redirect("gst:reports")
    store = _active_store(request)
    title, desc = GST_REPORTS_BY_SLUG[slug]
    start, end, preset, label = _parse_period(request)
    data = build_gst_report(request.shop, slug, start, end, store=store)

    export_fmt = (request.GET.get("export") or "").strip().lower()
    if export_fmt == "csv":
        resp = HttpResponse(build_gst_report_csv(title, data), content_type="text/csv; charset=utf-8")
        resp["Content-Disposition"] = f'attachment; filename="{slug}-{start}-{end}.csv"'
        return resp
    if export_fmt == "xlsx":
        resp = HttpResponse(
            build_gst_report_xlsx(title, data),
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        resp["Content-Disposition"] = f'attachment; filename="{slug}-{start}-{end}.xlsx"'
        return resp
    if export_fmt == "pdf":
        resp = HttpResponse(
            build_gst_report_pdf(title, data, request.shop.name, f"{start} to {end}"),
            content_type="application/pdf",
        )
        resp["Content-Disposition"] = f'attachment; filename="{slug}-{start}-{end}.pdf"'
        return resp
    if export_fmt == "json" and data.get("portal_json"):
        resp = HttpResponse(json.dumps(data["portal_json"], indent=2), content_type="application/json")
        resp["Content-Disposition"] = f'attachment; filename="{slug}-prep-{start}-{end}.json"'
        return resp

    return render(
        request,
        "gst/report_detail.html",
        {
            "active_gst_tab": "reports",
            "slug": slug,
            "title": title,
            "desc": desc,
            "data": data,
            "start": start, "end": end, "preset": preset, "period_label": label,
        },
    )


@login_required
def credit_notes_list(request):
    require_module(request, "gst_view")
    store = _active_store(request)
    notes = CreditNote.objects.filter(Store.scoped_q(store), shop=request.shop).select_related("sale", "sales_return")[:100]
    returns = SalesReturn.objects.filter(Store.scoped_q(store), shop=request.shop).select_related("sale", "customer")[:50]
    form = ManualNoteForm(request.POST or None)
    if request.method == "POST":
        require_module(request, "gst_returns")
        if form.is_valid():
            cd = form.cleaned_data
            tx = cd["taxable_amount"].quantize(Decimal("0.01"))
            rate = cd["gst_rate"]
            tax_amt = (tx * rate / Decimal("100")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            cess = cd["cess_amount"].quantize(Decimal("0.01"))
            cfg = StoreSettings.for_store(store)
            sup_code, _ = resolve_state_code(state_code=cfg.state_code, state_name=store.state, gstin=store.gst_no)
            pos_code = cd.get("place_of_supply_code") or sup_code
            stype = "inter" if (sup_code and pos_code and sup_code != pos_code) else "intra"
            if stype == "inter":
                cg = sg = ZERO; ig = tax_amt
            else:
                cg = (tax_amt / Decimal("2")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                sg = (tax_amt - cg).quantize(Decimal("0.01")); ig = ZERO
            CreditNote.objects.create(
                shop=request.shop, store=store, note_no=_next_credit_note_no(request.shop),
                issue_date=cd["issue_date"], party_name=cd["party_name"], party_gstin=cd["party_gstin"].upper(),
                place_of_supply_code=pos_code, supply_type=stype, taxable_amount=tx,
                cgst_amount=cg, sgst_amount=sg, igst_amount=ig, cess_amount=cess,
                total=(tx + tax_amt + cess).quantize(Decimal("0.01")), reason=cd["reason"], created_by=request.user,
            )
            messages.success(request, "Credit Note issued.")
            return redirect("gst:credit_notes")
    return render(
        request,
        "gst/credit_notes.html",
        {"active_gst_tab": "credit_notes", "notes": notes, "returns": returns, "form": form},
    )


@login_required
def debit_notes_list(request):
    require_module(request, "gst_view")
    store = _active_store(request)
    notes = DebitNote.objects.filter(Store.scoped_q(store), shop=request.shop).select_related("purchase", "purchase_return")[:100]
    form = ManualNoteForm(request.POST or None)
    if request.method == "POST":
        require_module(request, "gst_returns")
        if form.is_valid():
            cd = form.cleaned_data
            tx = cd["taxable_amount"].quantize(Decimal("0.01"))
            rate = cd["gst_rate"]
            tax_amt = (tx * rate / Decimal("100")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            cess = cd["cess_amount"].quantize(Decimal("0.01"))
            cfg = StoreSettings.for_store(store)
            sup_code, _ = resolve_state_code(state_code=cfg.state_code, state_name=store.state, gstin=store.gst_no)
            pos_code = cd.get("place_of_supply_code") or sup_code
            stype = "inter" if (sup_code and pos_code and sup_code != pos_code) else "intra"
            if stype == "inter":
                cg = sg = ZERO; ig = tax_amt
            else:
                cg = (tax_amt / Decimal("2")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                sg = (tax_amt - cg).quantize(Decimal("0.01")); ig = ZERO
            DebitNote.objects.create(
                shop=request.shop, store=store, note_no=_next_debit_note_no(request.shop),
                issue_date=cd["issue_date"], party_name=cd["party_name"], party_gstin=cd["party_gstin"].upper(),
                place_of_supply_code=pos_code, supply_type=stype, taxable_amount=tx,
                cgst_amount=cg, sgst_amount=sg, igst_amount=ig, cess_amount=cess,
                total=(tx + tax_amt + cess).quantize(Decimal("0.01")), reason=cd["reason"], created_by=request.user,
            )
            messages.success(request, "Debit Note issued.")
            return redirect("gst:debit_notes")
    return render(
        request,
        "gst/debit_notes.html",
        {"active_gst_tab": "debit_notes", "notes": notes, "form": form},
    )


@login_required
def sales_return_create(request, pk):
    require_module(request, "gst_returns")
    store = _active_store(request)
    sale = get_object_or_404(
        Sale.objects.select_related("customer", "store").prefetch_related("items__product"),
        pk=pk, shop=request.shop,
    )
    form = SalesReturnHeaderForm(request.POST or None)
    returnable_items = [it for it in sale.items.all() if it.returnable_qty > ZERO]
    if request.method == "POST" and form.is_valid():
        rows = []
        for it in returnable_items:
            raw = (request.POST.get(f"ret_qty_{it.pk}") or "").strip()
            if raw and Decimal(raw) > ZERO:
                rows.append({"sale_item_id": it.pk, "qty": raw})
        try:
            sret = create_sales_return(
                request.shop, store, request.user,
                sale=sale, items_data=rows,
                reason=form.cleaned_data["reason"],
                refund_mode=form.cleaned_data["refund_mode"],
                return_date=form.cleaned_data["return_date"],
            )
            messages.success(request, f"Sales Return {sret.return_no} & Credit Note {sret.credit_note.note_no} created.")
            return redirect("gst:credit_notes")
        except GSTError as exc:
            messages.error(request, str(exc))
    return render(
        request,
        "gst/sales_return_form.html",
        {"active_gst_tab": "credit_notes", "sale": sale, "items": returnable_items, "form": form},
    )
