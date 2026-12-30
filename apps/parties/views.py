from decimal import Decimal

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Count, Q, Sum
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from apps.catalog.views import require_shop
from apps.settings_app.doc_services import render_customer_whatsapp_message
from apps.settings_app.models import StoreSettings
from apps.tenants.models import Store
from .forms import build_party_form
from .models import Customer, CustomerCreditLedger, LoyaltyTransaction, Supplier
from .services import PartyError, adjust_loyalty_points, collect_customer_payment

MODELS = {"customers": Customer, "suppliers": Supplier}


def _collect_modes(request):
    store = getattr(request, "active_store", None) or Store.for_shop(request.shop)
    cfg = getattr(request, "store_settings", None) or StoreSettings.for_store(store)
    modes = [m for m in cfg.enabled_payment_modes() if m != "credit"]
    return modes or ["cash", "upi", "card"]


def _store_q(store, prefix=""):
    return Store.scoped_q(store, prefix)


@login_required
def party_list(request, kind):
    require_shop(request, module=kind)
    store = getattr(request, "active_store", None) or Store.for_shop(request.shop)
    sq = _store_q(store)
    qs = MODELS[kind].objects.filter(sq, shop=request.shop)
    q = (request.GET.get("q") or "").strip()
    if q:
        qs = qs.filter(Q(name__icontains=q) | Q(phone__icontains=q) | Q(code__icontains=q))
    only_due = request.GET.get("due") == "1"
    if kind == "customers" and only_due:
        qs = qs.filter(credit_balance__gt=0)
    parties = qs.order_by("name")
    total_due = (
        Customer.objects.filter(sq, shop=request.shop, credit_balance__gt=0).aggregate(t=Sum("credit_balance"))["t"]
        or Decimal("0.00")
    ) if kind == "customers" else Decimal("0.00")
    return render(
        request,
        "parties/list.html",
        {
            "parties": parties,
            "kind": kind,
            "q": q,
            "only_due": only_due,
            "total_due": total_due,
        },
    )


@login_required
def party_edit(request, kind, pk=None):
    require_shop(request, manage=kind == "suppliers", module=kind)
    model = MODELS[kind]
    store = getattr(request, "active_store", None) or Store.for_shop(request.shop)
    party = get_object_or_404(model, pk=pk, shop=request.shop) if pk else model(shop=request.shop, store=store)
    Form = build_party_form(model)
    form = Form(request.POST or None, instance=party)
    if form.is_valid():
        obj = form.save()
        if kind == "suppliers" and not pk and getattr(obj, "opening_balance", Decimal("0.00")) > 0:
            from apps.purchases.services import initialize_supplier_opening

            initialize_supplier_opening(obj, actor=request.user)
        return redirect(kind)
    title = ("Edit " if pk else "Add ") + model._meta.verbose_name
    return render(
        request,
        "parties/form.html",
        {
            "form": form,
            "title": title,
            "kind": kind,
            "code_generate_url": f"{kind}_code_generate",
        },
    )


@login_required
def party_code_generate(request, kind):
    require_shop(request, manage=kind == "suppliers", module=kind)
    return JsonResponse({"code": MODELS[kind].next_code(request.shop)})


@login_required
def customers_due(request):
    require_shop(request, module="customers")
    store = getattr(request, "active_store", None) or Store.for_shop(request.shop)
    sq = _store_q(store)
    q = (request.GET.get("q") or "").strip()
    qs = Customer.objects.filter(sq, shop=request.shop, credit_balance__gt=0)
    if q:
        qs = qs.filter(Q(name__icontains=q) | Q(phone__icontains=q) | Q(code__icontains=q))
    customers = list(
        qs.annotate(
            open_bills=Count("sale", filter=Q(sale__is_void=False, sale__due_amount__gt=0))
        ).order_by("-credit_balance", "name")
    )
    for c in customers:
        _, c.wa_due_url = render_customer_whatsapp_message(
            c, shop=request.shop, store=store, category="due_reminder"
        )
    total_due = qs.aggregate(t=Sum("credit_balance"))["t"] or Decimal("0.00")
    recent_payments = (
        CustomerCreditLedger.objects.filter(sq, shop=request.shop, entry_type=CustomerCreditLedger.EntryType.PAYMENT)
        .select_related("customer", "created_by")
        .order_by("-created_at", "-id")[:15]
    )
    last_wa_payment_url = request.session.pop("last_wa_payment_url", "")
    last_wa_payment_name = request.session.pop("last_wa_payment_name", "")
    return render(
        request,
        "parties/due_list.html",
        {
            "customers": customers,
            "total_due": total_due,
            "q": q,
            "payment_modes": _collect_modes(request),
            "recent_payments": recent_payments,
            "last_wa_payment_url": last_wa_payment_url,
            "last_wa_payment_name": last_wa_payment_name,
        },
    )


@login_required
def customer_statement(request, pk):
    require_shop(request, module="customers")
    from apps.sales.models import Sale

    customer = get_object_or_404(Customer, pk=pk, shop=request.shop)
    open_sales = Sale.objects.filter(
        shop=request.shop, customer=customer, is_void=False, due_amount__gt=0
    ).order_by("id")
    all_sales = Sale.objects.filter(shop=request.shop, customer=customer, is_void=False).order_by("-created_at")[:25]

    credit_entries = CustomerCreditLedger.objects.filter(shop=request.shop, customer=customer).select_related(
        "sale", "created_by"
    )
    from_date = (request.GET.get("from") or "").strip()
    to_date = (request.GET.get("to") or "").strip()
    if from_date:
        credit_entries = credit_entries.filter(created_at__date__gte=from_date)
    if to_date:
        credit_entries = credit_entries.filter(created_at__date__lte=to_date)

    loyalty_entries = LoyaltyTransaction.objects.filter(shop=request.shop, customer=customer).select_related(
        "sale", "created_by"
    )[:30]
    available_credit = (
        max(Decimal("0.00"), customer.credit_limit - customer.credit_balance)
        if customer.credit_limit is not None
        else None
    )
    store = getattr(request, "active_store", None) or Store.for_shop(request.shop)
    _, wa_due_url = render_customer_whatsapp_message(
        customer, shop=request.shop, store=store, category="due_reminder"
    )
    last_wa_payment_url = request.session.pop("last_wa_payment_url", "")
    last_wa_payment_name = request.session.pop("last_wa_payment_name", "")
    return render(
        request,
        "parties/statement.html",
        {
            "customer": customer,
            "open_sales": open_sales,
            "all_sales": all_sales,
            "credit_entries": credit_entries[:100],
            "loyalty_entries": loyalty_entries,
            "available_credit": available_credit,
            "payment_modes": _collect_modes(request),
            "from_date": from_date,
            "to_date": to_date,
            "wa_due_url": wa_due_url,
            "last_wa_payment_url": last_wa_payment_url,
            "last_wa_payment_name": last_wa_payment_name,
        },
    )


@login_required
@require_POST
def customer_collect_due(request, pk):
    require_shop(request, module="customers")
    customer = get_object_or_404(Customer, pk=pk, shop=request.shop)
    next_target = "customers_due" if request.POST.get("next") == "due" else "customers_statement"
    store = getattr(request, "active_store", None) or Store.for_shop(request.shop)
    pay_mode = request.POST.get("payment_mode") or "cash"
    try:
        entry = collect_customer_payment(
            request.shop,
            pk,
            request.user,
            amount=request.POST.get("amount"),
            payment_mode=pay_mode,
            store=store,
            note=request.POST.get("note") or "",
        )
        customer.refresh_from_db()
        _, wa_pay_url = render_customer_whatsapp_message(
            customer,
            shop=request.shop,
            store=store,
            category="payment_received",
            paid_amount=abs(entry.delta),
            payment_mode=pay_mode,
        )
        if wa_pay_url:
            request.session["last_wa_payment_url"] = wa_pay_url
            request.session["last_wa_payment_name"] = customer.name
        messages.success(
            request,
            f"Collected ₹{abs(entry.delta):.2f} ({entry.reference_no}). Remaining due: ₹{entry.balance_after:.2f}.",
        )
    except PartyError as e:
        messages.error(request, str(e))
    if next_target == "customers_due":
        return redirect("customers_due")
    return redirect("customers_statement", pk=pk)


@login_required
@require_POST
def customer_adjust_loyalty(request, pk):
    require_shop(request, manage=True, module="customers")
    get_object_or_404(Customer, pk=pk, shop=request.shop)
    try:
        delta = int(request.POST.get("delta") or 0)
        entry = adjust_loyalty_points(
            request.shop,
            pk,
            request.user,
            delta=delta,
            note=request.POST.get("note") or "",
        )
        messages.success(
            request,
            f"Adjusted loyalty points by {entry.points_delta:+d} pts. New balance: {entry.balance_after} pts.",
        )
    except ValueError:
        messages.error(request, "Enter a whole number for loyalty point adjustment.")
    except PartyError as e:
        messages.error(request, str(e))
    return redirect("customers_statement", pk=pk)
