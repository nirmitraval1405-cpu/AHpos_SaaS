from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.views.decorators.http import require_POST

from apps.sales.models import Sale
from apps.tenants.models import Store
from .doc_services import sync_doc_from_store_settings
from .entitlements import check_store_limit, has_entitlement, require_entitlement, shop_entitlements
from .models import StoreSettings
from .permissions import PlanLimitError, require_module, require_owner
from .store_forms import (
    CashManagementForm,
    CustomerSettingsForm,
    InventorySettingsForm,
    InvoiceSettingsForm,
    PaymentSettingsForm,
    ProductSettingsForm,
    ReceiptSettingsForm,
    SalesSettingsForm,
    StoreCustomizationForm,
    StoreInfoForm,
    StoreTimingsForm,
    TaxGstForm,
)

STORE_SECTIONS = [
    ("info", "Store Information", "store", None),
    ("tax", "Tax & GST Settings", "percent", None),
    ("invoice", "Invoice Settings", "file-text", None),
    ("receipt", "Receipt & Printing", "printer", None),
    ("payments", "Payment Settings", "credit-card", None),
    ("inventory", "Inventory Settings", "boxes", None),
    ("products", "Product Settings", "package", None),
    ("customers", "Customer Settings", "users", None),
    ("sales", "Sales Settings", "shopping-cart", None),
    ("cash", "Cash Management", "banknote", None),
    ("timings", "Store Timings", "clock", None),
    ("customization", "Customization", "palette", "advanced_customization"),
]

SECTION_FORMS = {
    "info": StoreInfoForm,
    "tax": TaxGstForm,
    "invoice": InvoiceSettingsForm,
    "receipt": ReceiptSettingsForm,
    "payments": PaymentSettingsForm,
    "inventory": InventorySettingsForm,
    "products": ProductSettingsForm,
    "customers": CustomerSettingsForm,
    "sales": SalesSettingsForm,
    "cash": CashManagementForm,
    "timings": StoreTimingsForm,
    "customization": StoreCustomizationForm,
}

ADVANCED_INVENTORY_FIELDS = (
    "enable_expiry_tracking",
    "enable_batch_tracking",
    "enable_serial_tracking",
    "require_adjustment_approval",
)


def _json_errors(form):
    return {k: [str(e) for e in v] for k, v in form.errors.items()}


def _resolve_store(request, explicit_id=None):
    if not request.user.can_access_all_branches():
        return Store.for_shop(request.shop, store_id=request.user.store_id)
    store_id = explicit_id or request.GET.get("store") or request.POST.get("store_id") or request.session.get("active_store_id")
    if store_id:
        store = Store.objects.filter(shop=request.shop, pk=store_id, is_active=True).first()
        if not store:
            raise Http404("Store not found.")
    else:
        store = Store.for_shop(request.shop)
    request.session["active_store_id"] = store.pk
    return store


@login_required
def store_settings_index(request, section="info"):
    require_module(request, "settings")
    if section not in SECTION_FORMS:
        section = "info"

    store = _resolve_store(request)
    cfg = StoreSettings.for_store(store)
    stores = list(Store.objects.filter(shop=request.shop, is_active=True))
    invoices_exist = Sale.objects.filter(shop=request.shop).exists()
    entitlements = shop_entitlements(request.shop)

    forms_ctx = {
        "info_form": StoreInfoForm(instance=store),
        "tax_form": TaxGstForm(instance=cfg),
        "invoice_form": InvoiceSettingsForm(instance=cfg, invoices_exist=invoices_exist),
        "receipt_form": ReceiptSettingsForm(instance=cfg),
        "payments_form": PaymentSettingsForm(instance=cfg),
        "inventory_form": InventorySettingsForm(instance=cfg),
        "products_form": ProductSettingsForm(instance=cfg),
        "customers_form": CustomerSettingsForm(instance=cfg),
        "sales_form": SalesSettingsForm(instance=cfg),
        "cash_form": CashManagementForm(instance=cfg),
        "timings_form": StoreTimingsForm(instance=cfg),
        "customization_form": StoreCustomizationForm(instance=cfg),
    }

    return render(
        request,
        "settings_app/store_index.html",
        {
            "active_section": section,
            "sections": [
                {"key": k, "label": lbl, "icon": ico, "entitlement": ent}
                for k, lbl, ico, ent in STORE_SECTIONS
            ],
            "store": store,
            "stores": stores,
            "cfg": cfg,
            "invoices_exist": invoices_exist,
            "entitlements": entitlements,
            "customization_locked": not entitlements["features"]["advanced_customization"],
            "is_owner": request.user.role in ("owner", "admin"),
            **forms_ctx,
        },
    )


@login_required
def store_branches(request):
    require_module(request, "settings")
    from apps.sales.services import financial_year
    active_store = _resolve_store(request)
    stores = list(Store.objects.filter(shop=request.shop).order_by("-is_main", "id"))
    entitlements = shop_entitlements(request.shop)
    fy = financial_year()
    branch_rows = []
    for st in stores:
        cfg = StoreSettings.for_store(st)
        try:
            sample = cfg.invoice_format.format(
                prefix=(cfg.invoice_prefix or "INV").strip() or "INV",
                fy=fy,
                store=(st.code or f"S{st.pk}").upper(),
                num="0001",
            )
        except Exception:
            sample = f"{cfg.invoice_prefix or 'INV'}/{fy}/0001"
        branch_rows.append({"store": st, "cfg": cfg, "sample_invoice": sample})
    return render(
        request,
        "settings_app/branches.html",
        {
            "active_store": active_store,
            "branch_rows": branch_rows,
            "active_count": sum(1 for st in stores if st.is_active),
            "entitlements": entitlements,
            "is_owner": request.user.role in ("owner", "admin"),
        },
    )


@login_required
@require_POST
def store_switch(request):
    require_module(request, "settings")
    store_id = request.POST.get("store_id")
    store = get_object_or_404(Store, pk=store_id, shop=request.shop, is_active=True)
    if not request.user.can_access_all_branches() and store.pk != request.user.store_id:
        return JsonResponse({"error": "You only have access to your assigned branch."}, status=403)
    request.session["active_store_id"] = store.pk
    return JsonResponse({"message": f"Switched to {store.name}.", "store_id": store.pk, "store_name": store.name})


@login_required
@require_POST
def store_create(request):
    if getattr(request, "shop", None) is None or request.user.role not in ("owner", "admin"):
        return JsonResponse({"error": "Only a business owner or admin can create branches."}, status=403)
    try:
        require_entitlement(request.shop, "multi_store")
        check_store_limit(request.shop)
    except PlanLimitError as e:
        return JsonResponse({"error": str(e)}, status=403)

    name = (request.POST.get("name") or "").strip()
    code = (request.POST.get("code") or "").strip().upper()
    city = (request.POST.get("city") or "").strip()
    phone = (request.POST.get("phone") or "").strip() or request.shop.phone
    email = (request.POST.get("email") or "").strip() or request.shop.email
    gst_no = (request.POST.get("gst_no") or "").strip().upper() or request.shop.gst_no
    address = (request.POST.get("address") or "").strip()
    if not name:
        return JsonResponse({"error": "Store name is required."}, status=400)
    if code and Store.objects.filter(shop=request.shop, code__iexact=code).exists():
        return JsonResponse({"error": "Another store already uses this store code."}, status=400)

    with transaction.atomic():
        store = Store.objects.create(
            shop=request.shop,
            name=name,
            code=code,
            city=city,
            email=email,
            phone=phone,
            gst_no=gst_no,
            address=address,
        )
        StoreSettings.for_store(store)
        request.session["active_store_id"] = store.pk

    return JsonResponse({"message": f"Created store {store.name}.", "store_id": store.pk})


@login_required
@require_POST
def store_save_section(request, section):
    require_module(request, "settings")
    form_cls = SECTION_FORMS.get(section)
    if not form_cls:
        return JsonResponse({"error": "Unknown store settings section."}, status=404)

    store = get_object_or_404(Store, pk=request.POST.get("store_id"), shop=request.shop, is_active=True)
    cfg = StoreSettings.for_store(store)

    # Backend entitlement enforcement
    if section == "customization":
        try:
            require_entitlement(request.shop, "advanced_customization")
        except PlanLimitError as e:
            return JsonResponse({"error": str(e)}, status=403)

    if section == "info":
        old_name = store.name
        form = form_cls(request.POST, request.FILES, instance=store)
        if not form.is_valid():
            return JsonResponse({"error": "Please fix the highlighted store fields.", "errors": _json_errors(form)}, status=400)
        obj = form.save(commit=False)
        if form.cleaned_data.get("remove_logo") and obj.logo:
            obj.logo.delete(save=False)
            obj.logo = ""
        obj.save()
        if cfg.display_name in (old_name, "Main Branch"):
            cfg.display_name = ""
            cfg.save(update_fields=["display_name"])
        if obj.is_main:
            request.shop.name = obj.name
            request.shop.email = obj.email
            request.shop.phone = obj.phone
            request.shop.gst_no = obj.gst_no
            request.shop.address = obj.address
            request.shop.save()
        sync_doc_from_store_settings(request.shop, obj, cfg, "info")
        return JsonResponse({
            "message": f"Saved store information for {obj.name}.",
            "store_name": obj.name,
            "logo_url": obj.logo.url if obj.logo else "",
        })

    kwargs = {"instance": cfg}
    if section == "invoice":
        kwargs["invoices_exist"] = Sale.objects.filter(shop=request.shop).exists()

    form = form_cls(request.POST, **kwargs)
    if not form.is_valid():
        return JsonResponse({"error": "Please fix the highlighted fields.", "errors": _json_errors(form)}, status=400)

    if section == "inventory" and not has_entitlement(request.shop, "advanced_inventory"):
        if any(form.cleaned_data.get(f) for f in ADVANCED_INVENTORY_FIELDS):
            return JsonResponse({"error": "Expiry, batch, serial tracking, and approval require a higher subscription plan."}, status=403)

    saved = form.save()
    if section == "tax" and saved.gst_enabled:
        request.shop.gst_no = store.gst_no or request.shop.gst_no
        request.shop.save(update_fields=["gst_no"])
    sync_doc_from_store_settings(request.shop, store, saved, section)

    return JsonResponse({"message": f"Saved {section} settings for {store.name}."})


@login_required
@require_POST
def store_reset_section(request, section):
    require_module(request, "settings")
    form_cls = SECTION_FORMS.get(section)
    if not form_cls or section == "info":
        return JsonResponse({"error": "This section cannot be reset."}, status=400)

    store = get_object_or_404(Store, pk=request.POST.get("store_id"), shop=request.shop, is_active=True)
    cfg = StoreSettings.for_store(store)
    fresh = StoreSettings(store=store)
    invoices_exist = Sale.objects.filter(shop=request.shop).exists()

    for field_name in form_cls.Meta.fields:
        if field_name == "invoice_starting_no" and invoices_exist:
            continue
        if field_name == "working_days":
            setattr(cfg, field_name, ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat"])
        elif field_name == "weekly_holidays":
            setattr(cfg, field_name, ["Sun"])
        elif field_name == "display_name":
            setattr(cfg, field_name, "")
        else:
            setattr(cfg, field_name, getattr(fresh, field_name))
    cfg.save()
    sync_doc_from_store_settings(request.shop, store, cfg, section)
    return JsonResponse({"message": f"Reset {section} settings to defaults."})
