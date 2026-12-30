import json
import os

from django.contrib.auth.decorators import login_required
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.views.decorators.http import require_POST

from apps.tenants.models import Store
from .doc_services import (
    DEFAULT_BRANDING,
    DEFAULT_INVOICE_CONFIG,
    DEFAULT_QUOTATION_CONFIG,
    DEFAULT_RECEIPT_CONFIG,
    DEFAULT_WHATSAPP_TEMPLATES,
    INVOICE_PRESETS,
    RECEIPT_PRESETS,
    SAMPLE_WHATSAPP_CONTEXT,
    WHATSAPP_CATEGORIES,
    WHATSAPP_CATEGORY_VARS,
    _seed_store_whatsapp_defaults,
    build_structured_whatsapp_body,
    clean_text,
    get_effective_doc_config,
    get_or_create_doc_customization,
    invalidate_doc_cache,
    render_whatsapp_template,
    sanitize_branding_config,
    sanitize_invoice_config,
    sanitize_quotation_config,
    sanitize_receipt_config,
    sanitize_wa_builder,
    validate_whatsapp_placeholders,
)
from .models import DocumentTemplate, ShopSettings, StoreSettings, WhatsAppMessageTemplate
from .permissions import require_module

ALLOWED_LOGO_EXTS = {".png", ".jpg", ".jpeg", ".webp"}
ALLOWED_LOGO_MIMES = {"image/png", "image/jpeg", "image/webp"}
MAX_LOGO_BYTES = 2 * 1024 * 1024

DOC_SECTIONS = [
    ("receipt", "Bill Receipt Customization", "receipt"),
    ("invoice", "GST Invoice Customization", "file-text"),
    ("quotation", "Quotation Customization", "file-spreadsheet"),
    ("whatsapp", "WhatsApp Message Templates", "message-square"),
    ("branding", "Document Appearance & Branding", "palette"),
    ("preview", "Preview & Testing", "eye"),
]


def _resolve_doc_store(request, explicit_id=None):
    if not request.user.can_access_all_branches():
        return Store.for_shop(request.shop, store_id=request.user.store_id)
    sid = explicit_id or request.GET.get("store") or request.POST.get("store_id") or request.session.get("active_store_id")
    if sid:
        store = Store.objects.filter(shop=request.shop, pk=sid, is_active=True).first()
        if not store:
            raise Http404("Store not found.")
    else:
        store = Store.for_shop(request.shop)
    request.session["active_store_id"] = store.pk
    return store


def _validate_logo_upload(f) -> str:
    if not f:
        return ""
    if f.size > MAX_LOGO_BYTES:
        return "Logo image must be 2 MB or smaller."
    ext = os.path.splitext(f.name or "")[1].lower()
    ctype = (getattr(f, "content_type", "") or "").lower()
    if ext not in ALLOWED_LOGO_EXTS or (ctype and ctype not in ALLOWED_LOGO_MIMES):
        return "Logo must be a valid PNG, JPG, or WEBP image."
    return ""


def _serialize_templates(shop, store) -> list[dict]:
    rows = DocumentTemplate.objects.filter(shop=shop, store=store)
    return [
        {
            "id": t.pk,
            "doc_type": t.doc_type,
            "name": t.name,
            "preset_key": t.preset_key,
            "config": t.config or {},
            "is_default": t.is_default,
        }
        for t in rows
    ]


def _serialize_wa_templates(shop, store) -> list[dict]:
    _seed_store_whatsapp_defaults(shop, store)
    doc = get_or_create_doc_customization(shop, store)
    raw_meta = (doc.branding_config or {}).get("wa_meta") or {}
    cat_meta = raw_meta.get("categories") if isinstance(raw_meta.get("categories"), dict) else {}
    by_cat = {
        t.category: t
        for t in WhatsAppMessageTemplate.objects.filter(shop=shop, store=store)
    }
    out = []
    for cat, label, desc in WHATSAPP_CATEGORIES:
        t = by_cat.get(cat)
        out.append({
            "category": cat,
            "label": label,
            "description": desc,
            "title": t.title if t else label,
            "body": t.body if t else DEFAULT_WHATSAPP_TEMPLATES.get(cat, ""),
            "is_enabled": t.is_enabled if t else True,
            "trigger_mode": t.trigger_mode if t else "manual",
            "variables": WHATSAPP_CATEGORY_VARS.get(cat, []),
            "default_body": DEFAULT_WHATSAPP_TEMPLATES.get(cat, ""),
            "builder": sanitize_wa_builder(cat, cat_meta.get(cat)),
        })
    return out


@login_required
def document_customization_view(request, section="receipt"):
    require_module(request, "settings")
    valid_keys = {k for k, _lbl, _ico in DOC_SECTIONS}
    if section not in valid_keys:
        section = "receipt"

    shop = request.shop
    store = _resolve_doc_store(request)
    stores = list(Store.objects.filter(shop=shop, is_active=True)) if request.user.can_access_all_branches() else [store]
    doc_obj = get_or_create_doc_customization(shop, store)
    effective = get_effective_doc_config(shop, store)
    wa_templates = _serialize_wa_templates(shop, store)
    saved_templates = _serialize_templates(shop, store)
    shop_cfg = ShopSettings.for_shop(shop)

    return render(
        request,
        "settings_app/documents.html",
        {
            "active_section": section,
            "sections": [{"key": k, "label": lbl, "icon": ico} for k, lbl, ico in DOC_SECTIONS],
            "store": store,
            "stores": stores,
            "doc_obj": doc_obj,
            "effective_json": json.dumps(effective),
            "wa_templates_json": json.dumps(wa_templates),
            "saved_templates_json": json.dumps(saved_templates),
            "receipt_presets_json": json.dumps(RECEIPT_PRESETS),
            "invoice_presets_json": json.dumps(INVOICE_PRESETS),
            "wa_sample_ctx_json": json.dumps({
                **SAMPLE_WHATSAPP_CONTEXT,
                "store_name": (effective.get("wa_meta") or {}).get("store_name_override") or effective["identity"]["business_name"],
                "store_phone": (effective.get("wa_meta") or {}).get("store_phone_override") or effective["identity"]["phone"] or SAMPLE_WHATSAPP_CONTEXT["store_phone"],
                "store_website": (effective.get("wa_meta") or {}).get("store_website_override") or effective["identity"].get("website") or SAMPLE_WHATSAPP_CONTEXT["store_website"],
                "store_address": (effective["identity"]["address"] or SAMPLE_WHATSAPP_CONTEXT["store_address"]).replace("\n", ", "),
                "business_name": (effective.get("wa_meta") or {}).get("store_name_override") or effective["identity"]["business_name"],
                "business_phone": (effective.get("wa_meta") or {}).get("store_phone_override") or effective["identity"]["phone"] or SAMPLE_WHATSAPP_CONTEXT["business_phone"],
                "business_address": (effective["identity"]["address"] or SAMPLE_WHATSAPP_CONTEXT["business_address"]).replace("\n", ", "),
            }),
            "defaults_json": json.dumps({
                "branding": DEFAULT_BRANDING,
                "receipt": DEFAULT_RECEIPT_CONFIG,
                "invoice": DEFAULT_INVOICE_CONFIG,
                "quotation": DEFAULT_QUOTATION_CONFIG,
            }),
            "shop_cfg": shop_cfg,
        },
    )


@login_required
@require_POST
def document_customization_save(request):
    require_module(request, "settings")
    shop = request.shop

    if request.content_type and "multipart/form-data" in request.content_type:
        store = _resolve_doc_store(request, request.POST.get("store_id"))
        doc_obj = get_or_create_doc_customization(shop, store)
        section = request.POST.get("section", "branding")
        raw_payload = request.POST.get("payload") or "{}"
        try:
            payload = json.loads(raw_payload)
        except ValueError:
            payload = {}
        logo_file = request.FILES.get("custom_logo")
        if logo_file:
            err = _validate_logo_upload(logo_file)
            if err:
                return JsonResponse({"error": err}, status=400)
            doc_obj.custom_logo = logo_file
        if request.POST.get("remove_logo") == "1":
            doc_obj.custom_logo = ""
    else:
        try:
            body = json.loads(request.body)
        except ValueError:
            return JsonResponse({"error": "Invalid JSON payload."}, status=400)
        store = _resolve_doc_store(request, body.get("store_id"))
        doc_obj = get_or_create_doc_customization(shop, store)
        section = body.get("section", "receipt")
        payload = body.get("config") or {}
        flags = body.get("flags") or {}
        if "receipt" in flags:
            doc_obj.enable_receipt_customization = bool(flags["receipt"])
        if "invoice" in flags:
            doc_obj.enable_invoice_customization = bool(flags["invoice"])
        if "quotation" in flags:
            doc_obj.enable_quotation_customization = bool(flags["quotation"])
        if "whatsapp" in flags:
            doc_obj.enable_whatsapp_customization = bool(flags["whatsapp"])

    scfg = StoreSettings.for_store(store)
    if section == "receipt":
        cleaned = sanitize_receipt_config(payload)
        doc_obj.receipt_config = cleaned
        # Keep legacy StoreSettings aligned for backwards compatibility
        scfg.receipt_width = cleaned["width"]
        scfg.receipt_header = cleaned["header_text"][:200]
        scfg.receipt_footer = cleaned["footer_text"][:200]
        scfg.receipt_thank_you = cleaned["thank_you_message"][:150] or scfg.receipt_thank_you
        scfg.rcpt_show_logo = cleaned["show_logo"]
        scfg.rcpt_show_name = cleaned["show_name"]
        scfg.rcpt_show_address = cleaned["show_address"]
        scfg.rcpt_show_phone = cleaned["show_contact"]
        scfg.rcpt_show_gstin = cleaned["show_gstin"]
        scfg.rcpt_show_barcode = cleaned["show_barcode"]
        scfg.rcpt_show_cashier = cleaned["show_cashier"]
        scfg.rcpt_show_customer = cleaned["show_customer_name"]
        scfg.rcpt_show_sku = cleaned["show_sku"]
        scfg.rcpt_show_discount = cleaned["show_discount"]
        scfg.rcpt_show_tax = cleaned["show_tax_breakdown"]
        scfg.rcpt_show_payment = cleaned["show_amount_received"]
        scfg.rcpt_show_change = cleaned["show_change"]
        scfg.save()
    elif section == "invoice":
        cleaned = sanitize_invoice_config(payload)
        doc_obj.invoice_config = cleaned
        scfg.invoice_header = cleaned["header_text"][:200]
        scfg.invoice_footer = cleaned["footer_text"][:250]
        scfg.invoice_terms = cleaned["terms_text"]
        scfg.inv_show_logo = cleaned["show_logo"]
        scfg.inv_show_gstin = cleaned["show_gstin"]
        scfg.inv_show_customer = cleaned["show_billing_address"]
        scfg.inv_show_hsn = cleaned["show_hsn"]
        scfg.inv_show_tax_breakdown = cleaned["show_total_tax"]
        scfg.inv_show_discount = cleaned["show_discount"]
        scfg.inv_show_payment = cleaned["show_payment_details"]
        scfg.save()
    elif section == "quotation":
        doc_obj.quotation_config = sanitize_quotation_config(payload)
    elif section == "branding":
        cleaned_b = sanitize_branding_config(payload)
        if isinstance(doc_obj.branding_config, dict) and "wa_meta" in doc_obj.branding_config:
            cleaned_b["wa_meta"] = doc_obj.branding_config["wa_meta"]
        doc_obj.branding_config = cleaned_b
    elif section == "flags":
        pass
    else:
        return JsonResponse({"error": "Unknown customization section."}, status=400)

    doc_obj.updated_by = request.user
    doc_obj.save()
    invalidate_doc_cache(shop.pk, store.pk)
    effective = get_effective_doc_config(shop, store)
    return JsonResponse({
        "message": f"Saved {section} customization for {store.name}.",
        "effective": effective,
    })


@login_required
@require_POST
def document_customization_reset(request):
    require_module(request, "settings")
    shop = request.shop
    try:
        body = json.loads(request.body)
    except ValueError:
        body = {}
    store = _resolve_doc_store(request, body.get("store_id"))
    doc_obj = get_or_create_doc_customization(shop, store)
    section = body.get("section", "receipt")

    if section in ("receipt", "all"):
        doc_obj.receipt_config = dict(DEFAULT_RECEIPT_CONFIG)
    if section in ("invoice", "all"):
        doc_obj.invoice_config = dict(DEFAULT_INVOICE_CONFIG)
    if section in ("quotation", "all"):
        doc_obj.quotation_config = dict(DEFAULT_QUOTATION_CONFIG)
    if section in ("branding", "all"):
        doc_obj.branding_config = dict(DEFAULT_BRANDING)
        if section == "all":
            doc_obj.custom_logo = ""

    doc_obj.updated_by = request.user
    doc_obj.save()
    invalidate_doc_cache(shop.pk, store.pk)
    return JsonResponse({
        "message": f"Reset {section} settings to default.",
        "effective": get_effective_doc_config(shop, store),
    })


@login_required
@require_POST
def document_template_manage(request):
    require_module(request, "settings")
    shop = request.shop
    try:
        body = json.loads(request.body)
    except ValueError:
        return JsonResponse({"error": "Invalid JSON payload."}, status=400)

    store = _resolve_doc_store(request, body.get("store_id"))
    action = body.get("action", "save")
    doc_type = body.get("doc_type", "receipt")
    if doc_type not in ("receipt", "invoice", "quotation"):
        return JsonResponse({"error": "Invalid document type."}, status=400)

    if action == "save":
        name = clean_text(body.get("name"), max_len=100)
        if not name:
            return JsonResponse({"error": "Template name is required."}, status=400)
        raw_cfg = body.get("config") or {}
        if doc_type == "receipt":
            cleaned = sanitize_receipt_config(raw_cfg)
        elif doc_type == "invoice":
            cleaned = sanitize_invoice_config(raw_cfg)
        else:
            cleaned = sanitize_quotation_config(raw_cfg)
        is_def = bool(body.get("is_default", False))
        if is_def:
            DocumentTemplate.objects.filter(shop=shop, store=store, doc_type=doc_type).update(is_default=False)
        tpl, _ = DocumentTemplate.objects.update_or_create(
            shop=shop,
            store=store,
            doc_type=doc_type,
            name=name,
            defaults={
                "preset_key": clean_text(body.get("preset_key"), max_len=40),
                "config": cleaned,
                "is_default": is_def,
            },
        )
        msg = f"Saved template '{tpl.name}'."
    else:
        tpl = get_object_or_404(DocumentTemplate, pk=body.get("template_id"), shop=shop, store=store)
        if action == "rename":
            new_name = clean_text(body.get("name"), max_len=100)
            if not new_name:
                return JsonResponse({"error": "New template name is required."}, status=400)
            if DocumentTemplate.objects.filter(shop=shop, store=store, doc_type=tpl.doc_type, name=new_name).exclude(pk=tpl.pk).exists():
                return JsonResponse({"error": "Another template already has that name."}, status=400)
            tpl.name = new_name
            tpl.save(update_fields=["name", "updated_at"])
            msg = f"Renamed template to '{tpl.name}'."
        elif action == "duplicate":
            base_name = f"{tpl.name[:85]} (Copy)"
            cand = base_name
            idx = 2
            while DocumentTemplate.objects.filter(shop=shop, store=store, doc_type=tpl.doc_type, name=cand).exists():
                cand = f"{tpl.name[:80]} (Copy {idx})"
                idx += 1
            tpl = DocumentTemplate.objects.create(
                shop=shop, store=store, doc_type=tpl.doc_type, name=cand,
                preset_key=tpl.preset_key, config=dict(tpl.config or {}), is_default=False,
            )
            msg = f"Duplicated as '{tpl.name}'."
        elif action == "set_default":
            DocumentTemplate.objects.filter(shop=shop, store=store, doc_type=tpl.doc_type).update(is_default=False)
            tpl.is_default = True
            tpl.save(update_fields=["is_default", "updated_at"])
            doc_obj = get_or_create_doc_customization(shop, store)
            if tpl.doc_type == "receipt":
                doc_obj.receipt_config = sanitize_receipt_config(tpl.config)
            elif tpl.doc_type == "invoice":
                doc_obj.invoice_config = sanitize_invoice_config(tpl.config)
            else:
                doc_obj.quotation_config = sanitize_quotation_config(tpl.config)
            doc_obj.updated_by = request.user
            doc_obj.save()
            invalidate_doc_cache(shop.pk, store.pk)
            msg = f"Applied '{tpl.name}' as default."
        elif action == "delete":
            name = tpl.name
            tpl.delete()
            msg = f"Deleted template '{name}'."
        else:
            return JsonResponse({"error": "Unsupported template action."}, status=400)

    return JsonResponse({
        "message": msg,
        "templates": _serialize_templates(shop, store),
        "effective": get_effective_doc_config(shop, store),
    })


@login_required
@require_POST
def whatsapp_template_manage(request):
    require_module(request, "settings")
    shop = request.shop
    try:
        body = json.loads(request.body)
    except ValueError:
        return JsonResponse({"error": "Invalid JSON payload."}, status=400)

    store = _resolve_doc_store(request, body.get("store_id"))
    category = body.get("category", "")
    valid_cats = {c for c, _l, _d in WHATSAPP_CATEGORIES}
    if category not in valid_cats:
        return JsonResponse({"error": "Invalid WhatsApp message category."}, status=400)

    action = body.get("action", "save")
    if action == "test_preview":
        msg_body = clean_text(body.get("body"), max_len=1500, multiline=True)
        unknown = validate_whatsapp_placeholders(category, msg_body)
        if unknown:
            return JsonResponse({"error": f"Unsupported placeholder(s): {', '.join('{{' + u + '}}' for u in unknown)}"}, status=400)
        eff = get_effective_doc_config(shop, store)
        ctx = {
            **SAMPLE_WHATSAPP_CONTEXT,
            "business_name": eff["identity"]["business_name"],
            "business_phone": eff["identity"]["phone"] or SAMPLE_WHATSAPP_CONTEXT["business_phone"],
            "business_address": (eff["identity"]["address"] or SAMPLE_WHATSAPP_CONTEXT["business_address"]).replace("\n", ", "),
        }
        rendered = render_whatsapp_template(msg_body, ctx)
        return JsonResponse({"preview": rendered, "length": len(rendered)})

    if action == "reset":
        default_body = DEFAULT_WHATSAPP_TEMPLATES.get(category, "")
        label = dict((c, l) for c, l, _d in WHATSAPP_CATEGORIES).get(category, category)
        WhatsAppMessageTemplate.objects.update_or_create(
            shop=shop, store=store, category=category,
            defaults={"title": label, "body": default_body, "is_enabled": True, "trigger_mode": "manual"},
        )
        doc_obj = get_or_create_doc_customization(shop, store)
        b_cfg = dict(doc_obj.branding_config or {})
        wa_meta = dict(b_cfg.get("wa_meta") or {})
        cats = dict(wa_meta.get("categories") or {})
        cats.pop(category, None)
        wa_meta["categories"] = cats
        b_cfg["wa_meta"] = wa_meta
        doc_obj.branding_config = b_cfg
        doc_obj.save(update_fields=["branding_config", "updated_at"])
        invalidate_doc_cache(shop.pk, store.pk)
        return JsonResponse({
            "message": f"Reset '{label}' template to default.",
            "wa_templates": _serialize_wa_templates(shop, store),
            "effective": get_effective_doc_config(shop, store),
        })

    if body.get("mode") == "structured":
        builder_clean = sanitize_wa_builder(category, body.get("builder"))
        msg_body = build_structured_whatsapp_body(category, builder_clean)
        doc_obj = get_or_create_doc_customization(shop, store)
        b_cfg = dict(doc_obj.branding_config or {})
        wa_meta = dict(b_cfg.get("wa_meta") or {})
        if "store_name_override" in body:
            wa_meta["store_name_override"] = clean_text(body.get("store_name_override"), max_len=150)
        if "store_phone_override" in body:
            wa_meta["store_phone_override"] = clean_text(body.get("store_phone_override"), max_len=30)
        if "store_website_override" in body:
            wa_meta["store_website_override"] = clean_text(body.get("store_website_override"), max_len=180)
        cats = dict(wa_meta.get("categories") or {})
        cats[category] = builder_clean
        wa_meta["categories"] = cats
        b_cfg["wa_meta"] = wa_meta
        doc_obj.branding_config = b_cfg
        doc_obj.save(update_fields=["branding_config", "updated_at"])
    else:
        msg_body = clean_text(body.get("body"), max_len=1500, multiline=True)
        if not msg_body:
            return JsonResponse({"error": "Message body cannot be empty."}, status=400)
        unknown = validate_whatsapp_placeholders(category, msg_body)
        if unknown:
            return JsonResponse(
                {"error": f"Unsupported placeholder(s) for this category: {', '.join('{{' + u + '}}' for u in unknown)}"},
                status=400,
            )
    trigger_mode = body.get("trigger_mode", "manual")
    if trigger_mode not in ("manual", "auto_prompt", "both"):
        trigger_mode = "manual"
    label = dict((c, l) for c, l, _d in WHATSAPP_CATEGORIES).get(category, category)
    title = clean_text(body.get("title"), max_len=100) or label

    WhatsAppMessageTemplate.objects.update_or_create(
        shop=shop,
        store=store,
        category=category,
        defaults={
            "title": title,
            "body": msg_body,
            "is_enabled": bool(body.get("is_enabled", True)),
            "trigger_mode": trigger_mode,
        },
    )
    invalidate_doc_cache(shop.pk, store.pk)
    return JsonResponse({
        "message": f"Saved WhatsApp template '{title}'.",
        "wa_templates": _serialize_wa_templates(shop, store),
        "effective": get_effective_doc_config(shop, store),
    })
