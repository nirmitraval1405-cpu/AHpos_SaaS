import csv
import uuid
from decimal import Decimal

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db.models import F, Q, Sum
from django.db.models.functions import Coalesce
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from apps.accounts.models import User
from apps.catalog.models import Product
from apps.catalog.views import require_shop
from apps.parties.models import Supplier, SupplierLedger
from apps.settings_app.permissions import require_module
from apps.tenants.models import Store
from .forms import (
    ItemFormSet,
    PurchaseForm,
    PurchaseReturnHeaderForm,
    SupplierAdjustmentForm,
    SupplierPaymentForm,
)
from .models import (
    Purchase,
    PurchasePayment,
    PurchaseReturn,
    ZERO,
)
from .services import (
    PurchaseError,
    adjust_supplier_ledger,
    approve_purchase_return,
    create_or_update_purchase,
    create_purchase_return,
    record_supplier_payment,
)


def _active_store(request):
    return getattr(request, "active_store", None) or Store.for_shop(request.shop)


def _has_perm(user, module: str) -> bool:
    return user.role in (User.Role.OWNER, User.Role.ADMIN) or user.has_module_perm(module)


def _filtered_bills_qs(request, store):
    sq = Store.scoped_q(store)
    qs = (
        Purchase.objects.filter(sq, shop=request.shop)
        .select_related("supplier", "store")
        .annotate(
            settled_total=F("paid_amount") + F("credit_applied") + F("returned_amount"),
            calc_outstanding=F("total") - (F("paid_amount") + F("credit_applied") + F("returned_amount")),
        )
    )
    q = (request.GET.get("q") or "").strip()
    if q:
        qs = qs.filter(
            Q(bill_no__icontains=q)
            | Q(supplier__name__icontains=q)
            | Q(supplier__code__icontains=q)
        )
    sup_id = request.GET.get("supplier")
    if sup_id:
        qs = qs.filter(supplier_id=sup_id)

    today = timezone.localdate()
    status_filter = (request.GET.get("status") or "").strip()
    if status_filter == "draft":
        qs = qs.filter(status=Purchase.Status.DRAFT)
    elif status_filter == "paid":
        qs = qs.filter(status=Purchase.Status.POSTED, calc_outstanding__lte=ZERO)
    elif status_filter == "overdue":
        qs = qs.filter(status=Purchase.Status.POSTED, calc_outstanding__gt=ZERO, due_date__lt=today)
    elif status_filter == "partial":
        qs = qs.filter(
            status=Purchase.Status.POSTED,
            calc_outstanding__gt=ZERO,
        ).filter(Q(paid_amount__gt=ZERO) | Q(credit_applied__gt=ZERO))
    elif status_filter == "unpaid":
        qs = qs.filter(
            status=Purchase.Status.POSTED,
            calc_outstanding__gt=ZERO,
            paid_amount__lte=ZERO,
            credit_applied__lte=ZERO,
        )

    sort = request.GET.get("sort") or "date_desc"
    sort_map = {
        "date_desc": ("-date", "-id"),
        "date_asc": ("date", "id"),
        "due_asc": ("due_date", "date", "-id"),
        "total_desc": ("-total", "-id"),
        "outstanding_desc": ("-calc_outstanding", "-id"),
    }
    return qs.order_by(*sort_map.get(sort, ("-date", "-id"))), {
        "q": q,
        "supplier_id": sup_id or "",
        "status": status_filter,
        "sort": sort,
    }


@login_required
def purchase_list(request):
    require_shop(request, module="purchases")
    store = _active_store(request)
    qs, filters = _filtered_bills_qs(request, store)
    paginator = Paginator(qs, 25)
    page_obj = paginator.get_page(request.GET.get("page"))
    suppliers = Supplier.objects.filter(Store.scoped_q(store), shop=request.shop).order_by("name")
    return render(
        request,
        "purchases/list.html",
        {
            "purchases": page_obj,
            "page_obj": page_obj,
            "suppliers": suppliers,
            "filters": filters,
            "active_tab": "purchases",
        },
    )


def _extract_items_from_formset(items_formset):
    rows = []
    for f in items_formset.forms:
        if not f.cleaned_data or f.cleaned_data.get("DELETE"):
            continue
        prod = f.cleaned_data.get("product")
        if prod is None:
            continue
        rows.append({
            "product": prod,
            "qty": f.cleaned_data.get("qty"),
            "cost_price": f.cleaned_data.get("cost_price"),
            "discount": f.cleaned_data.get("discount") or ZERO,
            "gst_rate": f.cleaned_data.get("gst_rate") or ZERO,
        })
    return rows


def _product_meta_map(shop, store):
    return {
        str(p.pk): {"cost": float(p.cost_price), "gst": float(p.gst_rate)}
        for p in Product.objects.filter(shop=shop, is_deleted=False).for_store(store)
    }


@login_required
def purchase_add(request):
    require_shop(request, manage=True, module="purchases")
    store = _active_store(request)
    purchase = Purchase(shop=request.shop, store=store)
    form = PurchaseForm(request.POST or None, instance=purchase, shop=request.shop, store=store)
    items = ItemFormSet(
        request.POST or None,
        instance=purchase,
        form_kwargs={"shop": request.shop, "store": store},
    )
    if request.method == "POST":
        if form.is_valid() and items.is_valid():
            rows = _extract_items_from_formset(items)
            try:
                saved = create_or_update_purchase(
                    request.shop,
                    store,
                    request.user,
                    supplier=form.cleaned_data["supplier"],
                    bill_no=form.cleaned_data["bill_no"],
                    date=form.cleaned_data["date"],
                    due_date=form.cleaned_data["due_date"],
                    status=form.cleaned_data["status"],
                    discount=form.cleaned_data["discount"] or ZERO,
                    additional_charges=form.cleaned_data["additional_charges"] or ZERO,
                    notes=form.cleaned_data["notes"],
                    items_data=rows,
                )
                messages.success(request, f"Purchase {saved.bill_no} ({saved.get_status_display()}) saved.")
                return redirect("purchase_detail", pk=saved.pk)
            except PurchaseError as exc:
                messages.error(request, str(exc))
        else:
            messages.error(request, "Please check the highlighted purchase fields and line items.")
    return render(
        request,
        "purchases/form.html",
        {
            "form": form,
            "items": items,
            "is_edit": False,
            "is_posted_edit": False,
            "product_meta": _product_meta_map(request.shop, store),
            "active_tab": "purchases",
        },
    )


@login_required
def purchase_edit(request, pk):
    require_shop(request, manage=True, module="purchases")
    store = _active_store(request)
    purchase = get_object_or_404(Purchase.objects.select_related("supplier", "store"), pk=pk, shop=request.shop)
    is_posted = purchase.status == Purchase.Status.POSTED
    if is_posted:
        require_module(request, "purchase_edit")
    if purchase.is_locked:
        messages.error(request, "This purchase is in a locked accounting period and cannot be edited.")
        return redirect("purchase_detail", pk=purchase.pk)

    form = PurchaseForm(
        request.POST or None,
        instance=purchase,
        shop=request.shop,
        store=purchase.store or store,
        is_posted_edit=is_posted,
    )
    items = ItemFormSet(
        request.POST or None,
        instance=purchase,
        form_kwargs={"shop": request.shop, "store": purchase.store or store},
    )
    if request.method == "POST":
        if form.is_valid() and items.is_valid():
            rows = _extract_items_from_formset(items)
            try:
                saved = create_or_update_purchase(
                    request.shop,
                    purchase.store or store,
                    request.user,
                    supplier=form.cleaned_data["supplier"],
                    bill_no=form.cleaned_data["bill_no"],
                    date=form.cleaned_data["date"],
                    due_date=form.cleaned_data["due_date"],
                    status=form.cleaned_data["status"],
                    discount=form.cleaned_data["discount"] or ZERO,
                    additional_charges=form.cleaned_data["additional_charges"] or ZERO,
                    notes=form.cleaned_data["notes"],
                    items_data=rows,
                    purchase=purchase,
                    edit_reason=form.cleaned_data.get("edit_reason", ""),
                )
                messages.success(request, f"Purchase {saved.bill_no} updated.")
                return redirect("purchase_detail", pk=saved.pk)
            except PurchaseError as exc:
                messages.error(request, str(exc))
        else:
            messages.error(request, "Please check the highlighted purchase fields and line items.")
    return render(
        request,
        "purchases/form.html",
        {
            "form": form,
            "items": items,
            "purchase": purchase,
            "is_edit": True,
            "is_posted_edit": is_posted,
            "product_meta": _product_meta_map(request.shop, purchase.store or store),
            "active_tab": "purchases",
        },
    )


@login_required
def purchase_detail(request, pk):
    require_shop(request, module="purchases")
    purchase = get_object_or_404(
        Purchase.objects.select_related("supplier", "store", "created_by").prefetch_related(
            "items__product",
            "payments__created_by",
            "returns__created_by",
            "returns__approved_by",
            "audit_logs__user",
        ),
        pk=pk,
        shop=request.shop,
    )
    return render(
        request,
        "purchases/detail.html",
        {
            "purchase": purchase,
            "can_edit": (not purchase.is_locked)
            and (
                purchase.status == Purchase.Status.DRAFT
                or (_has_perm(request.user, "purchase_edit") and request.user.role != User.Role.CASHIER)
            ),
            "can_pay": purchase.status == Purchase.Status.POSTED
            and purchase.outstanding_amount > ZERO
            and _has_perm(request.user, "supplier_payment_record"),
            "can_return": purchase.status == Purchase.Status.POSTED
            and not purchase.is_locked
            and _has_perm(request.user, "purchase_return_create"),
            "can_approve_mod": _has_perm(request.user, "purchase_approve"),
            "can_approve_return": _has_perm(request.user, "purchase_return_approve"),
            "can_view_ledger": _has_perm(request.user, "supplier_ledger_view"),
            "active_tab": "purchases",
        },
    )


@login_required
@require_POST
def purchase_toggle_lock(request, pk):
    require_module(request, "purchase_approve")
    purchase = get_object_or_404(Purchase, pk=pk, shop=request.shop)
    purchase.is_locked = not purchase.is_locked
    purchase.save(update_fields=["is_locked"])
    messages.success(
        request,
        f"Purchase {purchase.bill_no} {'locked against modifications' if purchase.is_locked else 'unlocked for editing'}.",
    )
    return redirect("purchase_detail", pk=purchase.pk)


@login_required
def payables_dashboard(request):
    require_module(request, "payables_view")
    store = _active_store(request)
    sq = Store.scoped_q(store)
    today = timezone.localdate()
    month_start = today.replace(day=1)

    posted_bills = Purchase.objects.filter(sq, shop=request.shop, status=Purchase.Status.POSTED)
    total_payables = posted_bills.aggregate(t=Coalesce(Sum("total"), ZERO))["t"]
    total_paid = PurchasePayment.objects.filter(sq, shop=request.shop).aggregate(t=Coalesce(Sum("amount"), ZERO))["t"]
    total_outstanding = (
        Supplier.objects.filter(sq, shop=request.shop).aggregate(t=Coalesce(Sum("payable_balance"), ZERO))["t"]
    )
    total_supplier_credit = (
        Supplier.objects.filter(sq, shop=request.shop).aggregate(t=Coalesce(Sum("credit_balance"), ZERO))["t"]
    )
    overdue_qs = posted_bills.annotate(
        calc_out=F("total") - (F("paid_amount") + F("credit_applied") + F("returned_amount"))
    ).filter(due_date__lt=today, calc_out__gt=ZERO)
    overdue_count = overdue_qs.count()
    overdue_amount = overdue_qs.aggregate(t=Coalesce(Sum("calc_out"), ZERO))["t"]

    month_paid = PurchasePayment.objects.filter(
        sq, shop=request.shop, payment_date__gte=month_start
    ).aggregate(t=Coalesce(Sum("amount"), ZERO))["t"]
    total_suppliers = Supplier.objects.filter(sq, shop=request.shop).count()

    bills_qs, filters = _filtered_bills_qs(request, store)
    paginator = Paginator(bills_qs, 15)
    page_obj = paginator.get_page(request.GET.get("page"))
    suppliers = Supplier.objects.filter(sq, shop=request.shop).order_by("name")
    recent_payments = (
        PurchasePayment.objects.filter(sq, shop=request.shop)
        .select_related("supplier", "purchase", "created_by")[:8]
    )

    return render(
        request,
        "purchases/payables_dashboard.html",
        {
            "kpis": {
                "total_payables": total_payables,
                "total_paid": total_paid,
                "total_outstanding": total_outstanding,
                "total_supplier_credit": total_supplier_credit,
                "overdue_count": overdue_count,
                "overdue_amount": overdue_amount,
                "month_paid": month_paid,
                "total_suppliers": total_suppliers,
            },
            "bills": page_obj,
            "page_obj": page_obj,
            "suppliers": suppliers,
            "filters": filters,
            "recent_payments": recent_payments,
            "can_record_payment": _has_perm(request.user, "supplier_payment_record"),
            "can_view_ledger": _has_perm(request.user, "supplier_ledger_view"),
            "active_tab": "payables",
        },
    )


@login_required
def supplier_bills(request):
    require_module(request, "payables_view")
    store = _active_store(request)
    bills_qs, filters = _filtered_bills_qs(request, store)
    paginator = Paginator(bills_qs, 25)
    page_obj = paginator.get_page(request.GET.get("page"))
    suppliers = Supplier.objects.filter(Store.scoped_q(store), shop=request.shop).order_by("name")
    return render(
        request,
        "purchases/bills_list.html",
        {
            "bills": page_obj,
            "page_obj": page_obj,
            "suppliers": suppliers,
            "filters": filters,
            "can_record_payment": _has_perm(request.user, "supplier_payment_record"),
            "active_tab": "bills",
        },
    )


@login_required
def supplier_payment_create(request, pk=None):
    require_module(request, "supplier_payment_record")
    store = _active_store(request)
    sq = Store.scoped_q(store)
    fixed_purchase = None
    if pk is not None:
        fixed_purchase = get_object_or_404(
            Purchase.objects.select_related("supplier", "store"), pk=pk, shop=request.shop
        )

    pre_sup_id = request.GET.get("supplier")
    initial = {"idempotency_key": str(uuid.uuid4())}
    if fixed_purchase is None and pre_sup_id:
        initial["supplier"] = pre_sup_id

    form = SupplierPaymentForm(
        request.POST or None,
        initial=initial,
        shop=request.shop,
        store=store,
        fixed_purchase=fixed_purchase,
    )
    if request.method == "POST" and form.is_valid():
        try:
            payment = record_supplier_payment(
                request.shop,
                store,
                request.user,
                supplier=form.cleaned_data["supplier"],
                purchase=fixed_purchase or form.cleaned_data.get("purchase"),
                amount=form.cleaned_data["amount"],
                apply_credit=form.cleaned_data.get("apply_credit") or ZERO,
                payment_mode=form.cleaned_data["payment_mode"],
                payment_date=form.cleaned_data["payment_date"],
                reference_no=form.cleaned_data.get("reference_no", ""),
                notes=form.cleaned_data.get("notes", ""),
                idempotency_key=form.cleaned_data.get("idempotency_key") or None,
            )
            messages.success(
                request,
                f"Recorded payment {payment.payment_no} (₹{payment.amount}) for {payment.supplier.name}.",
            )
            if fixed_purchase:
                return redirect("purchase_detail", pk=fixed_purchase.pk)
            return redirect("supplier_ledger", pk=payment.supplier_id)
        except PurchaseError as exc:
            messages.error(request, str(exc))

    suppliers_info = {
        str(s.pk): {
            "name": s.name,
            "payable": float(s.payable_balance),
            "credit": float(s.credit_balance),
        }
        for s in Supplier.objects.filter(sq, shop=request.shop)
    }
    bills_info = {
        str(b.pk): {
            "supplier_id": str(b.supplier_id),
            "bill_no": b.bill_no,
            "outstanding": float(b.outstanding_amount),
        }
        for b in Purchase.objects.filter(sq, shop=request.shop, status=Purchase.Status.POSTED)
        if b.outstanding_amount > ZERO
    }
    return render(
        request,
        "purchases/payment_form.html",
        {
            "form": form,
            "fixed_purchase": fixed_purchase,
            "suppliers_info": suppliers_info,
            "bills_info": bills_info,
            "active_tab": "payments",
        },
    )


@login_required
def payment_history(request):
    require_module(request, "payables_view")
    store = _active_store(request)
    sq = Store.scoped_q(store)
    qs = PurchasePayment.objects.filter(sq, shop=request.shop).select_related("supplier", "purchase", "created_by")

    q = (request.GET.get("q") or "").strip()
    if q:
        qs = qs.filter(
            Q(payment_no__icontains=q)
            | Q(supplier__name__icontains=q)
            | Q(reference_no__icontains=q)
            | Q(purchase__bill_no__icontains=q)
        )
    mode = (request.GET.get("mode") or "").strip()
    if mode:
        qs = qs.filter(payment_mode=mode)
    sup_id = request.GET.get("supplier")
    if sup_id:
        qs = qs.filter(supplier_id=sup_id)

    total_shown = qs.aggregate(t=Coalesce(Sum("amount"), ZERO))["t"]
    paginator = Paginator(qs, 25)
    page_obj = paginator.get_page(request.GET.get("page"))
    suppliers = Supplier.objects.filter(sq, shop=request.shop).order_by("name")
    return render(
        request,
        "purchases/payment_history.html",
        {
            "payments": page_obj,
            "page_obj": page_obj,
            "total_shown": total_shown,
            "suppliers": suppliers,
            "modes": PurchasePayment.Mode.choices,
            "filters": {"q": q, "mode": mode, "supplier_id": sup_id or ""},
            "can_record_payment": _has_perm(request.user, "supplier_payment_record"),
            "active_tab": "payments",
        },
    )


def _ledger_queryset(request, supplier):
    qs = (
        SupplierLedger.objects.filter(shop=request.shop, supplier=supplier)
        .select_related("purchase", "purchase_return", "created_by")
        .order_by("created_at", "id")
    )
    date_from = (request.GET.get("from") or "").strip()
    date_to = (request.GET.get("to") or "").strip()
    entry_type = (request.GET.get("type") or "").strip()
    if date_from:
        qs = qs.filter(created_at__date__gte=date_from)
    if date_to:
        qs = qs.filter(created_at__date__lte=date_to)
    if entry_type:
        qs = qs.filter(entry_type=entry_type)
    return qs, {"from": date_from, "to": date_to, "type": entry_type}


@login_required
def supplier_ledger(request, pk):
    require_module(request, "supplier_ledger_view")
    supplier = get_object_or_404(Supplier, pk=pk, shop=request.shop)
    qs, filters = _ledger_queryset(request, supplier)
    agg = qs.aggregate(
        total_credit=Coalesce(Sum("credit"), ZERO),
        total_debit=Coalesce(Sum("debit"), ZERO),
    )
    entries = list(qs)
    open_bills = [
        b
        for b in Purchase.objects.filter(
            shop=request.shop, supplier=supplier, status=Purchase.Status.POSTED
        ).order_by("-date", "-id")
        if b.outstanding_amount > ZERO
    ]
    adj_form = SupplierAdjustmentForm()
    return render(
        request,
        "parties/supplier_ledger.html",
        {
            "supplier": supplier,
            "entries": entries,
            "agg": agg,
            "open_bills": open_bills,
            "filters": filters,
            "entry_types": SupplierLedger.EntryType.choices,
            "adj_form": adj_form,
            "closing_net": (supplier.payable_balance - supplier.credit_balance).quantize(Decimal("0.01")),
            "can_record_payment": _has_perm(request.user, "supplier_payment_record"),
            "can_adjust": _has_perm(request.user, "purchase_approve"),
        },
    )


@login_required
def supplier_ledger_export(request, pk):
    require_module(request, "supplier_ledger_view")
    supplier = get_object_or_404(Supplier, pk=pk, shop=request.shop)
    qs, _ = _ledger_queryset(request, supplier)
    resp = HttpResponse(content_type="text/csv")
    resp["Content-Disposition"] = f'attachment; filename="supplier_ledger_{supplier.code or supplier.pk}.csv"'
    writer = csv.writer(resp)
    writer.writerow(["Date", "Reference", "Type", "Payment Mode", "Debit (-)", "Credit (+)", "Balance After", "Note"])
    for e in qs:
        writer.writerow([
            e.created_at.strftime("%Y-%m-%d %H:%M"),
            e.reference_no,
            e.get_entry_type_display(),
            e.payment_mode,
            f"{e.debit:.2f}",
            f"{e.credit:.2f}",
            f"{e.balance_after:.2f}",
            e.note,
        ])
    return resp


@login_required
@require_POST
def supplier_ledger_adjust(request, pk):
    require_module(request, "supplier_ledger_view")
    require_module(request, "purchase_approve")
    supplier = get_object_or_404(Supplier, pk=pk, shop=request.shop)
    form = SupplierAdjustmentForm(request.POST)
    if form.is_valid():
        try:
            adjust_supplier_ledger(
                request.shop,
                _active_store(request),
                request.user,
                supplier=supplier,
                adj_type=form.cleaned_data["adj_type"],
                amount=form.cleaned_data["amount"],
                note=form.cleaned_data["note"],
                reference_no=form.cleaned_data.get("reference_no", ""),
            )
            messages.success(request, "Supplier ledger adjustment recorded.")
        except PurchaseError as exc:
            messages.error(request, str(exc))
    else:
        messages.error(request, "Please fill all adjustment fields accurately.")
    return redirect("supplier_ledger", pk=supplier.pk)


@login_required
def purchase_returns_list(request):
    require_shop(request, module="purchases")
    store = _active_store(request)
    sq = Store.scoped_q(store)
    qs = PurchaseReturn.objects.filter(sq, shop=request.shop).select_related(
        "purchase", "supplier", "created_by", "approved_by"
    )
    q = (request.GET.get("q") or "").strip()
    if q:
        qs = qs.filter(
            Q(return_no__icontains=q)
            | Q(purchase__bill_no__icontains=q)
            | Q(supplier__name__icontains=q)
        )
    status_filter = (request.GET.get("status") or "").strip()
    if status_filter:
        qs = qs.filter(status=status_filter)

    paginator = Paginator(qs, 25)
    page_obj = paginator.get_page(request.GET.get("page"))
    return render(
        request,
        "purchases/returns_list.html",
        {
            "returns": page_obj,
            "page_obj": page_obj,
            "filters": {"q": q, "status": status_filter},
            "can_create_return": _has_perm(request.user, "purchase_return_create"),
            "can_approve_return": _has_perm(request.user, "purchase_return_approve"),
            "active_tab": "returns",
        },
    )


@login_required
def purchase_return_select(request):
    require_module(request, "purchase_return_create")
    store = _active_store(request)
    sq = Store.scoped_q(store)
    bills = (
        Purchase.objects.filter(sq, shop=request.shop, status=Purchase.Status.POSTED, is_locked=False)
        .select_related("supplier")
        .order_by("-date", "-id")[:50]
    )
    return render(
        request,
        "purchases/return_select.html",
        {"bills": bills, "active_tab": "returns"},
    )


@login_required
def purchase_return_create(request, pk):
    require_module(request, "purchase_return_create")
    store = _active_store(request)
    purchase = get_object_or_404(
        Purchase.objects.select_related("supplier", "store").prefetch_related("items__product"),
        pk=pk,
        shop=request.shop,
    )
    if purchase.status != Purchase.Status.POSTED or purchase.is_locked:
        messages.error(request, "Returns can only be recorded on unlocked Posted purchases.")
        return redirect("purchase_detail", pk=purchase.pk)

    can_approve = _has_perm(request.user, "purchase_return_approve")
    form = PurchaseReturnHeaderForm(request.POST or None)
    returnable_items = [it for it in purchase.items.all() if it.returnable_qty > ZERO]

    if request.method == "POST" and form.is_valid():
        rows = []
        for it in returnable_items:
            raw_qty = (request.POST.get(f"ret_qty_{it.pk}") or "").strip()
            if not raw_qty:
                continue
            try:
                q_val = Decimal(raw_qty)
            except Exception:
                q_val = ZERO
            if q_val > ZERO:
                rows.append({"purchase_item_id": it.pk, "qty": q_val})

        auto_approve = bool(request.POST.get("approve_now")) and can_approve
        try:
            ret = create_purchase_return(
                request.shop,
                purchase.store or store,
                request.user,
                purchase=purchase,
                reason=form.cleaned_data["reason"],
                return_date=form.cleaned_data["return_date"],
                notes=form.cleaned_data["notes"],
                items_data=rows,
                auto_approve=auto_approve,
            )
            messages.success(
                request,
                f"Purchase Return {ret.return_no} ({ret.get_status_display()}) saved.",
            )
            return redirect("purchase_return_detail", pk=ret.pk)
        except PurchaseError as exc:
            messages.error(request, str(exc))

    return render(
        request,
        "purchases/return_form.html",
        {
            "purchase": purchase,
            "returnable_items": returnable_items,
            "form": form,
            "can_approve": can_approve,
            "active_tab": "returns",
        },
    )


@login_required
def purchase_return_detail(request, pk):
    require_shop(request, module="purchases")
    ret = get_object_or_404(
        PurchaseReturn.objects.select_related("purchase", "supplier", "store", "created_by", "approved_by").prefetch_related(
            "items__product", "items__purchase_item"
        ),
        pk=pk,
        shop=request.shop,
    )
    return render(
        request,
        "purchases/return_detail.html",
        {
            "ret": ret,
            "can_approve_return": _has_perm(request.user, "purchase_return_approve"),
            "active_tab": "returns",
        },
    )


@login_required
@require_POST
def purchase_return_approve(request, pk):
    require_module(request, "purchase_return_approve")
    ret = get_object_or_404(PurchaseReturn, pk=pk, shop=request.shop)
    try:
        approved = approve_purchase_return(
            request.shop,
            _active_store(request),
            request.user,
            return_id=ret.pk,
        )
        messages.success(
            request,
            f"Purchase Return {approved.return_no} approved: stock deducted and ₹{approved.payable_reduced} reduced from payables (₹{approved.supplier_credit_added} supplier credit).",
        )
    except PurchaseError as exc:
        messages.error(request, str(exc))
    return redirect("purchase_return_detail", pk=ret.pk)
