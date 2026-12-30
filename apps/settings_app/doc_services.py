import re
from urllib.parse import quote

from django.core.cache import cache
from django.urls import reverse
from django.utils import timezone
from django.utils.html import strip_tags

from apps.tenants.models import Store
from .models import (
    DocumentCustomization,
    DocumentTemplate,
    ShopSettings,
    StoreSettings,
    WhatsAppMessageTemplate,
)

DOC_CACHE_TTL = 300
_HEX_COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")
_PLACEHOLDER_RE = re.compile(r"\{\{\s*([a-zA-Z0-9_]+)\s*\}\}")


def _doc_cache_key(shop_id: int, store_id: int | None) -> str:
    return f"ahpos:doc_custom:v1:{shop_id}:{store_id or 0}"


def invalidate_doc_cache(shop_id: int, store_id: int | None = None):
    cache.delete(_doc_cache_key(shop_id, store_id))
    cache.delete(_doc_cache_key(shop_id, None))
    cache.delete(_doc_cache_key(shop_id, 0))
    if store_id is None:
        for sid in Store.objects.filter(shop_id=shop_id).values_list("id", flat=True):
            cache.delete(_doc_cache_key(shop_id, sid))


def clean_text(val, *, max_len: int = 500, multiline: bool = False) -> str:
    raw = re.sub(r"<(script|style)\b[^>]*>.*?</\1>", "", str(val or ""), flags=re.I | re.S)
    text = strip_tags(raw)
    if not multiline:
        text = " ".join(text.split())
    else:
        lines = [ln.rstrip() for ln in text.replace("\r\n", "\n").split("\n")]
        text = "\n".join(lines).strip()
    return text[:max_len]


def sync_doc_from_store_settings(shop, store, scfg, section: str):
    """Keep an existing DocumentCustomization record and cache aligned with StoreSettings edits."""
    doc = DocumentCustomization.objects.filter(shop=shop, store=store).first()
    if doc is not None:
        if section == "receipt":
            cfg = dict(doc.receipt_config or {})
            cfg.update({
                "width": scfg.receipt_width,
                "show_logo": scfg.rcpt_show_logo,
                "show_name": scfg.rcpt_show_name,
                "show_address": scfg.rcpt_show_address,
                "show_contact": scfg.rcpt_show_phone,
                "show_gstin": scfg.rcpt_show_gstin,
                "header_text": scfg.receipt_header,
                "footer_text": scfg.receipt_footer,
                "thank_you_message": scfg.receipt_thank_you,
                "show_barcode": scfg.rcpt_show_barcode,
                "show_cashier": scfg.rcpt_show_cashier,
                "show_customer_name": scfg.rcpt_show_customer,
                "show_sku": scfg.rcpt_show_sku,
                "show_discount": scfg.rcpt_show_discount,
                "show_tax_breakdown": scfg.rcpt_show_tax,
                "show_amount_received": scfg.rcpt_show_payment,
                "show_change": scfg.rcpt_show_change,
            })
            doc.receipt_config = sanitize_receipt_config(cfg)
            doc.save(update_fields=["receipt_config", "updated_at"])
        elif section == "invoice":
            cfg = dict(doc.invoice_config or {})
            cfg.update({
                "header_text": scfg.invoice_header,
                "footer_text": scfg.invoice_footer,
                "terms_text": scfg.invoice_terms,
                "show_logo": scfg.inv_show_logo,
                "show_gstin": scfg.inv_show_gstin,
                "show_billing_address": scfg.inv_show_customer,
                "show_hsn": scfg.inv_show_hsn,
                "show_total_tax": scfg.inv_show_tax_breakdown,
                "show_discount": scfg.inv_show_discount,
                "show_payment_details": scfg.inv_show_payment,
            })
            doc.invoice_config = sanitize_invoice_config(cfg)
            doc.save(update_fields=["invoice_config", "updated_at"])
        elif section == "customization":
            b = dict(doc.branding_config or {})
            b["primary_color"] = clean_hex_color(scfg.primary_color, b.get("primary_color") or "#4f46e5")
            b["secondary_color"] = clean_hex_color(scfg.secondary_color, b.get("secondary_color") or "#0f172a")
            doc.branding_config = sanitize_branding_config(b)
            doc.save(update_fields=["branding_config", "updated_at"])
    invalidate_doc_cache(shop.pk, store.pk)


def clean_hex_color(val: str, default: str) -> str:
    s = str(val or "").strip()
    return s if _HEX_COLOR_RE.match(s) else default


def clean_int(val, default: int, lo: int, hi: int) -> int:
    try:
        num = int(float(val))
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, num))


# ---------------------------------------------------------------------------
# Default Configurations & Presets
# ---------------------------------------------------------------------------

DEFAULT_BRANDING = {
    "business_name": "",
    "address": "",
    "phone": "",
    "email": "",
    "gstin": "",
    "website": "",
    "branch_label": "",
    "logo_size": "md",          # sm | md | lg
    "logo_placement": "left",   # left | center | top | right
    "primary_color": "#4f46e5",
    "secondary_color": "#0f172a",
    "accent_color": "#f43f5e",
    "font_family": "sans",      # sans | mono | serif
    "header_layout": "split",   # stacked | split | banner
    "footer_layout": "centered",
    "border_style": "solid",    # solid | dashed | minimal
}

DEFAULT_RECEIPT_CONFIG = {
    "template_preset": "standard",
    "width": "80mm",            # 58mm | 80mm | A4
    "font_size": 12,
    "business_name_size": 15,
    "text_align": "left",
    "header_align": "center",
    "footer_align": "center",
    "line_spacing": "normal",   # compact | normal | relaxed
    "border_style": "dashed",   # dashed | solid | none
    "bold_totals": True,
    "header_text": "",
    "footer_text": "Goods once sold cannot be returned without original bill.",
    "thank_you_message": "Thank you for shopping! Visit us again.",
    # Content visibility toggles
    "show_logo": True,
    "show_name": True,
    "show_address": True,
    "show_contact": True,
    "show_gstin": True,
    "show_branch": True,
    "show_customer_name": True,
    "show_customer_phone": False,
    "show_cashier": True,
    "show_invoice_no": True,
    "show_datetime": True,
    "show_sku": False,
    "show_barcode": True,
    "show_hsn": False,
    "show_qty": True,
    "show_unit_price": True,
    "show_discount": True,
    "show_tax_breakdown": True,
    "show_cgst_sgst_igst": False,
    "show_subtotal": True,
    "show_grand_total": True,
    "show_amount_received": True,
    "show_change": True,
    "show_payment_method": True,
    "show_previous_balance": False,
    "show_loyalty_points": True,
}

RECEIPT_PRESETS = {
    "minimal": {
        "label": "Minimal",
        "config": {
            "template_preset": "minimal",
            "line_spacing": "compact",
            "border_style": "dashed",
            "show_logo": False,
            "show_address": False,
            "show_contact": True,
            "show_gstin": False,
            "show_branch": False,
            "show_customer_phone": False,
            "show_cashier": False,
            "show_sku": False,
            "show_barcode": False,
            "show_hsn": False,
            "show_tax_breakdown": False,
            "show_cgst_sgst_igst": False,
            "show_previous_balance": False,
            "show_loyalty_points": False,
            "header_text": "",
            "footer_text": "",
        },
    },
    "standard": {
        "label": "Standard Retail",
        "config": {
            **DEFAULT_RECEIPT_CONFIG,
            "template_preset": "standard",
        },
    },
    "detailed_gst": {
        "label": "Detailed GST",
        "config": {
            **DEFAULT_RECEIPT_CONFIG,
            "template_preset": "detailed_gst",
            "show_gstin": True,
            "show_customer_phone": True,
            "show_sku": True,
            "show_hsn": True,
            "show_tax_breakdown": True,
            "show_cgst_sgst_igst": True,
            "show_previous_balance": True,
            "header_text": "TAX INVOICE / RETAIL RECEIPT",
        },
    },
    "premium": {
        "label": "Premium",
        "config": {
            **DEFAULT_RECEIPT_CONFIG,
            "template_preset": "premium",
            "line_spacing": "relaxed",
            "border_style": "solid",
            "bold_totals": True,
            "business_name_size": 17,
            "show_logo": True,
            "show_branch": True,
            "show_customer_phone": True,
            "show_loyalty_points": True,
            "show_previous_balance": True,
            "header_text": "Quality Craft & Retail Store",
            "thank_you_message": "Thank you for choosing us! See you again soon.",
        },
    },
}

DEFAULT_INVOICE_CONFIG = {
    "template_preset": "classic_gst",
    "paper_size": "A4",
    "orientation": "portrait",   # portrait | landscape
    "logo_placement": "left",    # left | center | right
    "header_layout": "split",    # split | centered | boxed
    "footer_layout": "split",    # split | centered
    "table_style": "bordered",   # bordered | striped | minimal
    "font_family": "sans",       # sans | serif | mono
    "font_size": 12,
    "primary_color": "#4f46e5",
    "secondary_color": "#0f172a",
    "border_style": "solid",     # solid | light | none
    "signature_placement": "right",  # right | left | none
    "invoice_title": "TAX INVOICE",
    "header_text": "",
    "footer_text": "Thank you for your business!",
    "terms_text": "1. Goods once sold will not be taken back.\n2. Subject to local jurisdiction.",
    "bank_details": "",
    "payment_details": "",
    "authorized_signature_label": "Authorized Signatory",
    # Visibility toggles
    "show_logo": True,
    "show_name": True,
    "show_address": True,
    "show_gstin": True,
    "show_contact": True,
    "show_invoice_no": True,
    "show_invoice_date": True,
    "show_due_date": False,
    "show_billing_address": True,
    "show_shipping_address": False,
    "show_customer_gstin": True,
    "show_place_of_supply": True,
    "show_hsn": True,
    "show_taxable": True,
    "show_cgst": True,
    "show_sgst": True,
    "show_igst": True,
    "show_discount": True,
    "show_total_tax": True,
    "show_grand_total": True,
    "show_amount_in_words": True,
    "show_payment_details": True,
    "show_bank_details": True,
    "show_signature": True,
}

INVOICE_PRESETS = {
    "classic_gst": {
        "label": "Classic GST",
        "config": {
            **DEFAULT_INVOICE_CONFIG,
            "template_preset": "classic_gst",
            "table_style": "bordered",
            "header_layout": "split",
        },
    },
    "modern_business": {
        "label": "Modern Business",
        "config": {
            **DEFAULT_INVOICE_CONFIG,
            "template_preset": "modern_business",
            "header_layout": "boxed",
            "table_style": "striped",
            "border_style": "light",
            "primary_color": "#4f46e5",
            "secondary_color": "#0f172a",
        },
    },
    "minimal": {
        "label": "Minimal",
        "config": {
            **DEFAULT_INVOICE_CONFIG,
            "template_preset": "minimal",
            "table_style": "minimal",
            "border_style": "none",
            "show_logo": False,
            "show_shipping_address": False,
            "show_bank_details": False,
            "show_signature": False,
        },
    },
    "professional_retail": {
        "label": "Professional Retail",
        "config": {
            **DEFAULT_INVOICE_CONFIG,
            "template_preset": "professional_retail",
            "header_layout": "centered",
            "logo_placement": "center",
            "table_style": "striped",
            "show_due_date": True,
            "show_shipping_address": True,
            "show_bank_details": True,
            "show_signature": True,
        },
    },
}

DEFAULT_QUOTATION_CONFIG = {
    "layout": "modern",          # classic | modern | minimal
    "title": "QUOTATION / ESTIMATE",
    "prefix": "QT",
    "validity_days": 15,
    "primary_color": "#4f46e5",
    "secondary_color": "#0f172a",
    "header_text": "Valid for 15 days from date of issue.",
    "footer_text": "Looking forward to serving you!",
    "terms_text": "1. Prices are subject to stock availability at confirmation.\n2. Delivery timeline confirmed on order approval.",
    "notes_text": "",
    "authorized_signature_label": "Authorized Signatory",
    "show_logo": True,
    "show_business_info": True,
    "show_customer": True,
    "show_sku": True,
    "show_discount": True,
    "show_tax": True,
    "show_terms": True,
    "show_notes": True,
    "show_signature": True,
}

# ---------------------------------------------------------------------------
# WhatsApp Message Categories, Variables & Default Templates
# ---------------------------------------------------------------------------

WHATSAPP_CATEGORIES = [
    ("sales_bill", "Sales Bill Message", "Sent or shared right after POS checkout."),
    ("invoice_share", "Invoice Sharing Message", "Used when sharing a GST tax invoice."),
    ("order_confirm", "Order Confirmation", "Sent when a customer order is confirmed."),
    ("order_ready", "Order Ready for Pickup", "Notify customer when order is packed."),
    ("order_dispatched", "Order Dispatched", "Notify customer when order is shipped/dispatched."),
    ("payment_received", "Payment Received", "Confirmation after collecting due or payment."),
    ("payment_pending", "Payment Pending Reminder", "Polite reminder for pending payment."),
    ("due_reminder", "Customer Outstanding Balance Reminder", "Account-level Udhar / credit balance reminder."),
    ("purchase_order", "Purchase Order Notification", "Supplier purchase order communication."),
    ("customer_greeting", "Birthday / Customer Greeting", "Warm customer celebration or festival greeting."),
    ("promo_message", "Custom Promotional Message", "Promotional offers, launches, and announcements."),
]

WHATSAPP_CATEGORY_VARS = {
    "sales_bill": [
        "store_name", "store_phone", "store_address", "store_website", "store_header",
        "cashier_name", "customer_name", "business_name", "invoice_number", "invoice_date",
        "items_breakdown", "items_count", "subtotal", "total_amount", "discount",
        "invoice_total", "payment_breakdown", "paid_amount", "change_amount",
        "balance_due", "balance_amount", "payment_status", "payment_method",
        "invoice_link", "product_names", "business_phone", "business_address",
    ],
    "invoice_share": [
        "store_name", "store_phone", "store_address",
        "customer_name", "business_name", "invoice_number", "invoice_date",
        "total_amount", "discount", "invoice_total", "paid_amount",
        "balance_due", "balance_amount", "payment_status", "payment_method",
        "invoice_link", "product_names", "business_phone", "business_address",
    ],
    "order_confirm": [
        "store_name", "store_phone", "store_address",
        "customer_name", "business_name", "order_number", "order_status",
        "total_amount", "invoice_total", "product_names", "business_phone", "business_address",
    ],
    "order_ready": [
        "store_name", "store_phone", "store_address",
        "customer_name", "business_name", "order_number", "order_status",
        "total_amount", "invoice_total", "product_names", "business_phone", "business_address",
    ],
    "order_dispatched": [
        "store_name", "store_phone", "store_address",
        "customer_name", "business_name", "order_number", "order_status",
        "product_names", "business_phone", "business_address",
    ],
    "payment_received": [
        "store_name", "store_phone", "store_address",
        "customer_name", "business_name", "invoice_number", "invoice_date",
        "paid_amount", "balance_due", "balance_amount", "payment_status", "payment_method", "business_phone",
    ],
    "payment_pending": [
        "store_name", "store_phone", "store_address",
        "customer_name", "business_name", "invoice_number", "invoice_date",
        "total_amount", "invoice_total", "paid_amount", "balance_due", "balance_amount", "payment_status", "business_phone",
    ],
    "due_reminder": [
        "store_name", "store_phone", "store_address",
        "customer_name", "business_name", "balance_due", "balance_amount", "business_phone", "business_address",
    ],
    "purchase_order": [
        "store_name", "store_phone", "store_address",
        "customer_name", "business_name", "order_number", "invoice_date",
        "total_amount", "invoice_total", "product_names", "business_phone", "business_address",
    ],
    "customer_greeting": [
        "store_name", "store_phone", "store_address",
        "customer_name", "business_name", "business_phone", "business_address",
    ],
    "promo_message": [
        "store_name", "store_phone", "store_address",
        "customer_name", "business_name", "product_names", "business_phone", "business_address",
    ],
}

_DIVIDER = "━━━━━━━━━━━━━━━"

DEFAULT_WHATSAPP_TEMPLATES = {
    "sales_bill": (
        "{{store_header}}\n\n"
        "Receipt No.: {{invoice_number}}\n"
        "Date & Time: {{invoice_date}}\n"
        "User: {{cashier_name}}\n\n"
        "----------------------------------------\n"
        "{{items_breakdown}}\n"
        "----------------------------------------\n"
        "Items count: {{items_count}}\n"
        "Subtotal: ₹{{subtotal}}\n"
        "TOTAL: ₹{{total_amount}}\n"
        "{{payment_breakdown}}\n"
        "Paid amount: ₹{{paid_amount}}\n"
        "Change: ₹{{change_amount}}\n\n"
        "Thank you! Visit again."
    ),
    "invoice_share": (
        "Thank you for shopping with {{store_name}}! 💚\n\n"
        "Dear {{customer_name}},\n\n"
        "Please find your GST tax invoice details below.\n\n"
        f"{_DIVIDER}\n"
        "🧾 INVOICE DETAILS\n\n"
        "Invoice No: {{invoice_number}}\n"
        "Date: {{invoice_date}}\n"
        "Total Amount: ₹{{total_amount}}\n"
        "Discount: ₹{{discount}}\n\n"
        f"{_DIVIDER}\n"
        "💳 PAYMENT SUMMARY\n\n"
        "Paid Amount: ₹{{paid_amount}}\n"
        "Balance Due: ₹{{balance_due}}\n"
        "Payment Status: {{payment_status}}\n\n"
        f"{_DIVIDER}\n"
        "📄 View / Download Invoice\n"
        "{{invoice_link}}\n\n"
        "Thank you for choosing us! We truly appreciate your support.\n\n"
        "{{store_name}}\n"
        "{{store_phone}}"
    ),
    "order_confirm": (
        "Thank you for shopping with {{store_name}}! 💚\n\n"
        "Dear {{customer_name}},\n\n"
        "Your order {{order_number}} has been confirmed.\n\n"
        f"{_DIVIDER}\n"
        "📦 ORDER DETAILS\n\n"
        "Order No: {{order_number}}\n"
        "Items: {{product_names}}\n"
        "Total Amount: ₹{{total_amount}}\n\n"
        "Thank you for choosing us!\n\n"
        "{{store_name}}\n"
        "{{store_phone}}"
    ),
    "order_ready": (
        "Hello {{customer_name}},\n\n"
        "Good news! Your order {{order_number}} is ready for pickup at {{store_name}}.\n\n"
        f"{_DIVIDER}\n"
        "📍 PICKUP DETAILS\n\n"
        "Address: {{store_address}}\n"
        "Contact: {{store_phone}}\n\n"
        "Thank you for choosing us!\n\n"
        "{{store_name}}\n"
        "{{store_phone}}"
    ),
    "order_dispatched": (
        "Hello {{customer_name}},\n\n"
        "Your order {{order_number}} ({{product_names}}) has been dispatched by {{store_name}}.\n"
        "Status: {{order_status}}\n\n"
        "Thank you for choosing us!\n\n"
        "{{store_name}}\n"
        "{{store_phone}}"
    ),
    "payment_received": (
        "Thank you for your payment at {{store_name}}! 💚\n\n"
        "Dear {{customer_name}},\n\n"
        "We have received your payment successfully.\n\n"
        f"{_DIVIDER}\n"
        "💳 PAYMENT RECEIPT\n\n"
        "Paid Amount: ₹{{paid_amount}}\n"
        "Balance Due: ₹{{balance_due}}\n"
        "Payment Mode: {{payment_method}}\n\n"
        "Thank you for your prompt payment!\n\n"
        "{{store_name}}\n"
        "{{store_phone}}"
    ),
    "payment_pending": (
        "Hello {{customer_name}},\n\n"
        "This is a friendly reminder from {{store_name}} regarding your pending payment.\n\n"
        f"{_DIVIDER}\n"
        "💳 PAYMENT SUMMARY\n\n"
        "Balance Due: ₹{{balance_due}}\n\n"
        "Please reach out if you have already completed the payment.\n\n"
        "{{store_name}}\n"
        "{{store_phone}}"
    ),
    "due_reminder": (
        "Hello {{customer_name}},\n\n"
        "This is a friendly reminder from {{store_name}} regarding your account balance.\n\n"
        f"{_DIVIDER}\n"
        "💳 BALANCE SUMMARY\n\n"
        "Balance Due: ₹{{balance_due}}\n\n"
        "Thank you for your continued support!\n\n"
        "{{store_name}}\n"
        "{{store_phone}}"
    ),
    "purchase_order": (
        "Hello {{customer_name}},\n\n"
        "New Purchase Order {{order_number}} from {{store_name}}.\n\n"
        f"{_DIVIDER}\n"
        "📦 ORDER DETAILS\n\n"
        "Items: {{product_names}}\n"
        "Estimated Total: ₹{{total_amount}}\n\n"
        "{{store_name}}\n"
        "{{store_phone}}"
    ),
    "customer_greeting": (
        "Warm greetings from {{store_name}}! 💚\n\n"
        "Dear {{customer_name}},\n\n"
        "Wishing you a wonderful day ahead! Thank you for being part of our store family.\n\n"
        "{{store_name}}\n"
        "{{store_phone}}"
    ),
    "promo_message": (
        "Special update from {{store_name}}! 💚\n\n"
        "Dear {{customer_name}},\n\n"
        "Check out {{product_names}} at {{store_name}}!\n\n"
        "{{store_name}}\n"
        "{{store_phone}}"
    ),
}

# Previous untouched defaults so existing unmodified rows upgrade automatically
LEGACY_DEFAULT_WHATSAPP_BODIES = {
    "Hello {{customer_name}},\n\nThank you for shopping with {{business_name}}!\n\nYour bill details:\nInvoice No: {{invoice_number}}\nTotal Amount: ₹{{invoice_total}}\nPaid Amount: ₹{{paid_amount}}\n\nWe appreciate your business. Visit us again!",
    (
        "Thank you for shopping with {{store_name}}! 💚\n\n"
        "Dear {{customer_name}},\n\n"
        "Your purchase invoice has been generated successfully.\n\n"
        f"{_DIVIDER}\n"
        "🧾 INVOICE DETAILS\n\n"
        "Invoice No: {{invoice_number}}\n"
        "Date: {{invoice_date}}\n"
        "Total Amount: ₹{{total_amount}}\n"
        "Discount: ₹{{discount}}\n\n"
        f"{_DIVIDER}\n"
        "💳 PAYMENT SUMMARY\n\n"
        "Paid Amount: ₹{{paid_amount}}\n"
        "Balance Due: ₹{{balance_due}}\n"
        "Payment Status: {{payment_status}}\n\n"
        f"{_DIVIDER}\n"
        "📄 View / Download Invoice\n"
        "{{invoice_link}}\n\n"
        "Thank you for choosing us! We truly appreciate your support.\n\n"
        "{{store_name}}\n"
        "{{store_phone}}"
    ),
    "Hello {{customer_name}},\n\nPlease find your GST Invoice details from {{business_name}}:\nInvoice No: {{invoice_number}}\nDate: {{invoice_date}}\nTotal Amount: ₹{{invoice_total}}\nPayment Mode: {{payment_method}}\n\nFor support call {{business_phone}}.",
    "Hello {{customer_name}},\n\nYour order {{order_number}} has been successfully confirmed.\n\nThank you for choosing {{business_name}}!",
    "Hello {{customer_name}},\n\nGood news! Your order {{order_number}} is ready for pickup at {{business_name}}.\nAddress: {{business_address}}\nContact: {{business_phone}}",
    "Hello {{customer_name}},\n\nYour order {{order_number}} ({{product_names}}) has been dispatched by {{business_name}}.\nStatus: {{order_status}}\nCall {{business_phone}} for assistance.",
    "Hello {{customer_name}},\n\nWe have received your payment of ₹{{paid_amount}} via {{payment_method}} at {{business_name}}.\nRemaining Balance: ₹{{balance_amount}}\n\nThank you!",
    "Hello {{customer_name}},\n\nThis is a friendly reminder from {{business_name}} regarding your pending payment of ₹{{balance_amount}}.\n\nPlease contact us if you have already completed the payment.\n\nThank you!",
    "Hello {{customer_name}},\n\nThis is a friendly reminder from {{business_name}} regarding your pending balance of ₹{{balance_amount}}.\nPlease reach out on {{business_phone}} for any clarification.\n\nThank you!",
    "Hello {{customer_name}},\n\nNew Purchase Order {{order_number}} from {{business_name}}.\nItems: {{product_names}}\nEstimated Total: ₹{{invoice_total}}\nContact: {{business_phone}}",
    "Hello {{customer_name}},\n\nWarm greetings from {{business_name}}! Wishing you a wonderful day ahead.\nVisit us soon at {{business_address}}.",
    "Hello {{customer_name}},\n\nSpecial update from {{business_name}}! Check out {{product_names}} at our store.\nVisit: {{business_address}} · Call: {{business_phone}}",
}

DEFAULT_WA_STRUCTURED = {
    "sales_bill": {
        "greeting_text": "",
        "closing_text": "Thank you! Visit again.",
        "show_discount": True,
        "show_payment_summary": True,
        "show_invoice_link": False,
        "show_store_phone": True,
        "show_customer_name": False,
        "show_website": True,
        "extra_details": [],
    },
    "invoice_share": {
        "greeting_text": "Please find your GST tax invoice details below.",
        "closing_text": "Thank you for choosing us! We truly appreciate your support.",
        "show_discount": True,
        "show_payment_summary": True,
        "show_invoice_link": True,
        "show_store_phone": True,
        "show_customer_name": True,
        "show_website": False,
        "extra_details": [],
    },
}

SAMPLE_WHATSAPP_CONTEXT = {
    "store_name": "Artyflakes Junagadh",
    "store_phone": "+91 98765 43210",
    "store_address": "B-1 Samvad Complex, Talav Gate, Junagadh - 362001",
    "store_website": "www.Artyflakes.com",
    "store_header": "Artyflakes Junagadh\nB-1 Samvad Complex, Talav Gate, Junagadh - 362001\nJunagadh\nIndia\nPhone: +91 98765 43210\nwww.Artyflakes.com",
    "cashier_name": "Priyank Raval",
    "customer_name": "Aarav Patel",
    "business_name": "Artyflakes Junagadh",
    "invoice_number": "AF-2026-0071",
    "invoice_date": "30-12-2026 16:15",
    "items_breakdown": "Artyflakes Hand Made Paper Colour Scrap Book - Black ( A5 Size )\n1x ₹300.00 (-16.67%)  =  ₹250.00",
    "items_count": "1",
    "subtotal": "250.00",
    "total_amount": "250.00",
    "discount": "50.00",
    "invoice_total": "250.00",
    "payment_breakdown": "Cash: ₹250.00",
    "paid_amount": "250.00",
    "change_amount": "0.00",
    "balance_due": "0.00",
    "balance_amount": "0.00",
    "payment_status": "Paid",
    "payment_method": "CASH",
    "invoice_link": "https://ahpos.in/sales/104/pdf/",
    "order_number": "ORD-0104",
    "order_status": "Confirmed",
    "product_names": "Epoxy Resin 1kg, Silicone Coaster Mould",
    "business_phone": "+91 98765 43210",
    "business_address": "MG Road, Junagadh, Gujarat",
}


def sanitize_wa_builder(category: str, raw: dict | None) -> dict:
    """Return error-proof structured settings for the WhatsApp guided editor."""
    cat_defaults = DEFAULT_WA_STRUCTURED.get(category) or {
        "greeting_text": "",
        "closing_text": "Thank you for choosing us!",
        "show_discount": False,
        "show_payment_summary": True,
        "show_invoice_link": False,
        "show_store_phone": True,
        "show_customer_name": True,
        "show_website": False,
        "extra_details": [],
    }
    raw = raw if isinstance(raw, dict) else {}
    extras = []
    for item in (raw.get("extra_details") or [])[:10]:
        if isinstance(item, dict):
            lbl = clean_text(item.get("label"), max_len=40)
            val = clean_text(item.get("value"), max_len=200)
            if lbl or val:
                extras.append({"label": lbl, "value": val})
    return {
        "greeting_text": clean_text(raw.get("greeting_text"), max_len=240, multiline=True) or cat_defaults["greeting_text"],
        "closing_text": clean_text(raw.get("closing_text"), max_len=240, multiline=True) or cat_defaults["closing_text"],
        "show_discount": bool(raw.get("show_discount", cat_defaults["show_discount"])),
        "show_payment_summary": bool(raw.get("show_payment_summary", cat_defaults["show_payment_summary"])),
        "show_invoice_link": bool(raw.get("show_invoice_link", cat_defaults["show_invoice_link"])),
        "show_store_phone": bool(raw.get("show_store_phone", cat_defaults["show_store_phone"])),
        "show_customer_name": bool(raw.get("show_customer_name", cat_defaults.get("show_customer_name", True))),
        "show_website": bool(raw.get("show_website", cat_defaults.get("show_website", True))),
        "extra_details": extras,
    }


def build_structured_whatsapp_body(category: str, builder: dict) -> str:
    """Compile safe WhatsApp template body without allowing user syntax errors in placeholders."""
    b = sanitize_wa_builder(category, builder)
    if category == "sales_bill":
        extra_lines = []
        for row in b["extra_details"]:
            if row["label"] and row["value"]:
                extra_lines.append(f"{row['label']}: {row['value']}")
            elif row["value"] or row["label"]:
                extra_lines.append(row["value"] or row["label"])

        meta_lines = [
            "Receipt No.: {{invoice_number}}",
            "Date & Time: {{invoice_date}}",
            "User: {{cashier_name}}",
        ]
        if b["show_customer_name"]:
            meta_lines.append("Customer: {{customer_name}}")
        totals_lines = [
            "Items count: {{items_count}}",
            "Subtotal: ₹{{subtotal}}",
            "TOTAL: ₹{{total_amount}}",
        ]
        if b["show_payment_summary"]:
            totals_lines.extend([
                "{{payment_breakdown}}",
                "Paid amount: ₹{{paid_amount}}",
                "Change: ₹{{change_amount}}",
            ])
        footer_parts = [b["closing_text"]]
        if b["show_website"]:
            footer_parts.append("Our Website\n{{store_website}}")
        if extra_lines:
            footer_parts.append("\n".join(extra_lines))
        if b["show_invoice_link"]:
            footer_parts.append("Invoice PDF: {{invoice_link}}")

        return (
            "{{store_header}}\n\n"
            + "\n".join(meta_lines)
            + "\n\n----------------------------------------\n"
            + "{{items_breakdown}}\n"
            + "----------------------------------------\n"
            + "\n".join(totals_lines)
            + "\n\n"
            + "\n\n".join(p for p in footer_parts if p)
        )

    extras_block = ""
    if b["extra_details"]:
        lines = []
        for row in b["extra_details"]:
            if row["label"] and row["value"]:
                lines.append(f"{row['label']}: {row['value']}")
            elif row["value"] or row["label"]:
                lines.append(row["value"] or row["label"])
        if lines:
            extras_block = f"\n\n{_DIVIDER}\nℹ️ ADDITIONAL DETAILS\n\n" + "\n".join(lines)

    sig = "{{store_name}}" + ("\n{{store_phone}}" if b["show_store_phone"] else "")

    if category == "invoice_share":
        parts = [
            "Thank you for shopping with {{store_name}}! 💚",
            "\n\nDear {{customer_name}},",
            f"\n\n{b['greeting_text']}",
            f"\n\n{_DIVIDER}\n🧾 INVOICE DETAILS\n\nInvoice No: {{{{invoice_number}}}}\nDate: {{{{invoice_date}}}}\nTotal Amount: ₹{{{{total_amount}}}}",
        ]
        if b["show_discount"]:
            parts.append("\nDiscount: ₹{{discount}}")
        if b["show_payment_summary"]:
            parts.append(
                f"\n\n{_DIVIDER}\n💳 PAYMENT SUMMARY\n\nPaid Amount: ₹{{{{paid_amount}}}}\nBalance Due: ₹{{{{balance_due}}}}\nPayment Status: {{{{payment_status}}}}"
            )
        if b["show_invoice_link"]:
            parts.append(f"\n\n{_DIVIDER}\n📄 View / Download Invoice\n{{{{invoice_link}}}}")
        if extras_block:
            parts.append(extras_block)
        parts.append(f"\n\n{b['closing_text']}\n\n{sig}")
        return "".join(parts)

    base_map = {
        "payment_received": (
            f"Thank you for your payment at {{{{store_name}}}}! 💚\n\nDear {{{{customer_name}}}},\n\n{b['greeting_text'] or 'We have received your payment successfully.'}"
            + (f"\n\n{_DIVIDER}\n💳 PAYMENT RECEIPT\n\nPaid Amount: ₹{{{{paid_amount}}}}\nBalance Due: ₹{{{{balance_due}}}}\nPayment Mode: {{{{payment_method}}}}" if b["show_payment_summary"] else "")
        ),
        "payment_pending": (
            f"Hello {{{{customer_name}}}},\n\n{b['greeting_text'] or 'This is a friendly reminder from {{store_name}} regarding your pending payment.'}"
            + (f"\n\n{_DIVIDER}\n💳 PAYMENT SUMMARY\n\nBalance Due: ₹{{{{balance_due}}}}" if b["show_payment_summary"] else "")
        ),
        "due_reminder": (
            f"Hello {{{{customer_name}}}},\n\n{b['greeting_text'] or 'This is a friendly reminder from {{store_name}} regarding your account balance.'}"
            + (f"\n\n{_DIVIDER}\n💳 BALANCE SUMMARY\n\nBalance Due: ₹{{{{balance_due}}}}" if b["show_payment_summary"] else "")
        ),
        "order_confirm": f"Thank you for shopping with {{{{store_name}}}}! 💚\n\nDear {{{{customer_name}}}},\n\n{b['greeting_text'] or 'Your order {{order_number}} has been confirmed.'}\n\n{_DIVIDER}\n📦 ORDER DETAILS\n\nOrder No: {{{{order_number}}}}\nItems: {{{{product_names}}}}\nTotal Amount: ₹{{{{total_amount}}}}",
        "order_ready": f"Hello {{{{customer_name}}}},\n\n{b['greeting_text'] or 'Good news! Your order {{order_number}} is ready for pickup at {{store_name}}.'}\n\n{_DIVIDER}\n📍 PICKUP DETAILS\n\nAddress: {{{{store_address}}}}\nContact: {{{{store_phone}}}}",
        "order_dispatched": f"Hello {{{{customer_name}}}},\n\n{b['greeting_text'] or 'Your order {{order_number}} ({{product_names}}) has been dispatched by {{store_name}}.'}\nStatus: {{{{order_status}}}}",
        "purchase_order": f"Hello {{{{customer_name}}}},\n\n{b['greeting_text'] or 'New Purchase Order {{order_number}} from {{store_name}}.'}\n\n{_DIVIDER}\n📦 ORDER DETAILS\n\nItems: {{{{product_names}}}}\nEstimated Total: ₹{{{{total_amount}}}}",
        "customer_greeting": f"Warm greetings from {{{{store_name}}}}! 💚\n\nDear {{{{customer_name}}}},\n\n{b['greeting_text'] or 'Wishing you a wonderful day ahead! Thank you for being part of our store family.'}",
        "promo_message": f"Special update from {{{{store_name}}}}! 💚\n\nDear {{{{customer_name}}}},\n\n{b['greeting_text'] or 'Check out {{product_names}} at {{store_name}}!'}",
    }
    head = base_map.get(category) or DEFAULT_WHATSAPP_TEMPLATES.get(category, "")
    return f"{head}{extras_block}\n\n{b['closing_text']}\n\n{sig}".strip()


# ---------------------------------------------------------------------------
# Sanitization, Validation & Safe Template Interpolation
# ---------------------------------------------------------------------------

def validate_whatsapp_placeholders(category: str, body: str) -> list[str]:
    allowed = set(WHATSAPP_CATEGORY_VARS.get(category, []))
    found = _PLACEHOLDER_RE.findall(body or "")
    return sorted({name for name in found if name not in allowed})


def render_whatsapp_template(body: str, context: dict) -> str:
    """Safely substitute {{placeholder}} tokens without template execution."""
    def _sub(match):
        key = match.group(1)
        val = context.get(key)
        return "" if val is None else str(val)

    return _PLACEHOLDER_RE.sub(_sub, body or "").strip()


def sanitize_branding_config(raw: dict, fallback_store=None, fallback_cfg=None) -> dict:
    out = dict(DEFAULT_BRANDING)
    if isinstance(raw, dict):
        out["business_name"] = clean_text(raw.get("business_name"), max_len=150)
        out["address"] = clean_text(raw.get("address"), max_len=300, multiline=True)
        out["phone"] = clean_text(raw.get("phone"), max_len=30)
        out["email"] = clean_text(raw.get("email"), max_len=120)
        out["gstin"] = clean_text(raw.get("gstin"), max_len=20).upper()
        out["website"] = clean_text(raw.get("website"), max_len=180)
        out["branch_label"] = clean_text(raw.get("branch_label"), max_len=100)
        if raw.get("logo_size") in ("sm", "md", "lg"):
            out["logo_size"] = raw["logo_size"]
        if raw.get("logo_placement") in ("left", "center", "right", "top"):
            out["logo_placement"] = raw["logo_placement"]
        out["primary_color"] = clean_hex_color(raw.get("primary_color"), DEFAULT_BRANDING["primary_color"])
        out["secondary_color"] = clean_hex_color(raw.get("secondary_color"), DEFAULT_BRANDING["secondary_color"])
        out["accent_color"] = clean_hex_color(raw.get("accent_color"), DEFAULT_BRANDING["accent_color"])
        if raw.get("font_family") in ("sans", "mono", "serif"):
            out["font_family"] = raw["font_family"]
        if raw.get("header_layout") in ("stacked", "split", "banner"):
            out["header_layout"] = raw["header_layout"]
        if raw.get("footer_layout") in ("centered", "split"):
            out["footer_layout"] = raw["footer_layout"]
        if raw.get("border_style") in ("solid", "dashed", "minimal"):
            out["border_style"] = raw["border_style"]
    return out


def sanitize_receipt_config(raw: dict) -> dict:
    out = dict(DEFAULT_RECEIPT_CONFIG)
    if not isinstance(raw, dict):
        return out
    preset = raw.get("template_preset")
    if preset in RECEIPT_PRESETS:
        out["template_preset"] = preset
    elif preset == "custom":
        out["template_preset"] = "custom"
    if raw.get("width") in ("58mm", "80mm", "A4"):
        out["width"] = raw["width"]
    out["font_size"] = clean_int(raw.get("font_size"), 12, 9, 18)
    out["business_name_size"] = clean_int(raw.get("business_name_size"), 15, 11, 26)
    if raw.get("text_align") in ("left", "center"):
        out["text_align"] = raw["text_align"]
    if raw.get("header_align") in ("left", "center"):
        out["header_align"] = raw["header_align"]
    if raw.get("footer_align") in ("left", "center"):
        out["footer_align"] = raw["footer_align"]
    if raw.get("line_spacing") in ("compact", "normal", "relaxed"):
        out["line_spacing"] = raw["line_spacing"]
    if raw.get("border_style") in ("dashed", "solid", "none"):
        out["border_style"] = raw["border_style"]
    out["header_text"] = clean_text(raw.get("header_text"), max_len=300, multiline=True)
    out["footer_text"] = clean_text(raw.get("footer_text"), max_len=500, multiline=True)
    out["thank_you_message"] = clean_text(raw.get("thank_you_message"), max_len=200)
    for k, v in DEFAULT_RECEIPT_CONFIG.items():
        if isinstance(v, bool) and k in raw:
            out[k] = bool(raw[k])
    return out


def sanitize_invoice_config(raw: dict) -> dict:
    out = dict(DEFAULT_INVOICE_CONFIG)
    if not isinstance(raw, dict):
        return out
    preset = raw.get("template_preset")
    if preset in INVOICE_PRESETS or preset == "custom":
        out["template_preset"] = preset
    if raw.get("orientation") in ("portrait", "landscape"):
        out["orientation"] = raw["orientation"]
    if raw.get("logo_placement") in ("left", "center", "right"):
        out["logo_placement"] = raw["logo_placement"]
    if raw.get("header_layout") in ("split", "centered", "boxed"):
        out["header_layout"] = raw["header_layout"]
    if raw.get("footer_layout") in ("split", "centered"):
        out["footer_layout"] = raw["footer_layout"]
    if raw.get("table_style") in ("bordered", "striped", "minimal"):
        out["table_style"] = raw["table_style"]
    if raw.get("font_family") in ("sans", "serif", "mono"):
        out["font_family"] = raw["font_family"]
    out["font_size"] = clean_int(raw.get("font_size"), 12, 9, 16)
    out["primary_color"] = clean_hex_color(raw.get("primary_color"), DEFAULT_INVOICE_CONFIG["primary_color"])
    out["secondary_color"] = clean_hex_color(raw.get("secondary_color"), DEFAULT_INVOICE_CONFIG["secondary_color"])
    if raw.get("border_style") in ("solid", "light", "none"):
        out["border_style"] = raw["border_style"]
    if raw.get("signature_placement") in ("right", "left", "none"):
        out["signature_placement"] = raw["signature_placement"]
    out["invoice_title"] = clean_text(raw.get("invoice_title"), max_len=60) or "TAX INVOICE"
    out["header_text"] = clean_text(raw.get("header_text"), max_len=300, multiline=True)
    out["footer_text"] = clean_text(raw.get("footer_text"), max_len=400, multiline=True)
    out["terms_text"] = clean_text(raw.get("terms_text"), max_len=1000, multiline=True)
    out["bank_details"] = clean_text(raw.get("bank_details"), max_len=500, multiline=True)
    out["payment_details"] = clean_text(raw.get("payment_details"), max_len=500, multiline=True)
    out["authorized_signature_label"] = clean_text(raw.get("authorized_signature_label"), max_len=80) or "Authorized Signatory"
    for k, v in DEFAULT_INVOICE_CONFIG.items():
        if isinstance(v, bool) and k in raw:
            out[k] = bool(raw[k])
    return out


def sanitize_quotation_config(raw: dict) -> dict:
    out = dict(DEFAULT_QUOTATION_CONFIG)
    if not isinstance(raw, dict):
        return out
    if raw.get("layout") in ("classic", "modern", "minimal"):
        out["layout"] = raw["layout"]
    out["title"] = clean_text(raw.get("title"), max_len=60) or "QUOTATION / ESTIMATE"
    out["prefix"] = clean_text(raw.get("prefix"), max_len=12).upper() or "QT"
    out["validity_days"] = clean_int(raw.get("validity_days"), 15, 1, 365)
    out["primary_color"] = clean_hex_color(raw.get("primary_color"), DEFAULT_QUOTATION_CONFIG["primary_color"])
    out["secondary_color"] = clean_hex_color(raw.get("secondary_color"), DEFAULT_QUOTATION_CONFIG["secondary_color"])
    out["header_text"] = clean_text(raw.get("header_text"), max_len=300, multiline=True)
    out["footer_text"] = clean_text(raw.get("footer_text"), max_len=400, multiline=True)
    out["terms_text"] = clean_text(raw.get("terms_text"), max_len=1000, multiline=True)
    out["notes_text"] = clean_text(raw.get("notes_text"), max_len=500, multiline=True)
    out["authorized_signature_label"] = clean_text(raw.get("authorized_signature_label"), max_len=80) or "Authorized Signatory"
    for k, v in DEFAULT_QUOTATION_CONFIG.items():
        if isinstance(v, bool) and k in raw:
            out[k] = bool(raw[k])
    return out


# ---------------------------------------------------------------------------
# Resolution, Caching & Runtime Integration Helpers
# ---------------------------------------------------------------------------

def get_or_create_doc_customization(shop, store=None) -> DocumentCustomization:
    if store is not None:
        obj = DocumentCustomization.objects.filter(shop=shop, store=store).first()
        if obj:
            return obj
    shop_default = DocumentCustomization.objects.filter(shop=shop, store__isnull=True).first()
    if store is None:
        if shop_default:
            return shop_default
        return DocumentCustomization.objects.create(shop=shop, store=None)
    # Create branch record seeded from business default or StoreSettings defaults
    if shop_default:
        return DocumentCustomization.objects.create(
            shop=shop,
            store=store,
            enable_receipt_customization=shop_default.enable_receipt_customization,
            enable_invoice_customization=shop_default.enable_invoice_customization,
            enable_quotation_customization=shop_default.enable_quotation_customization,
            enable_whatsapp_customization=shop_default.enable_whatsapp_customization,
            branding_config=dict(shop_default.branding_config or {}),
            receipt_config=dict(shop_default.receipt_config or {}),
            invoice_config=dict(shop_default.invoice_config or {}),
            quotation_config=dict(shop_default.quotation_config or {}),
        )
    scfg = StoreSettings.for_store(store)
    return DocumentCustomization.objects.create(
        shop=shop,
        store=store,
        receipt_config={
            **DEFAULT_RECEIPT_CONFIG,
            "width": scfg.receipt_width,
            "show_logo": scfg.rcpt_show_logo,
            "show_name": scfg.rcpt_show_name,
            "show_address": scfg.rcpt_show_address,
            "show_contact": scfg.rcpt_show_phone,
            "show_gstin": scfg.rcpt_show_gstin,
            "header_text": scfg.receipt_header,
            "footer_text": scfg.receipt_footer,
            "thank_you_message": scfg.receipt_thank_you,
            "show_barcode": scfg.rcpt_show_barcode,
            "show_cashier": scfg.rcpt_show_cashier,
            "show_customer_name": scfg.rcpt_show_customer,
            "show_sku": scfg.rcpt_show_sku,
            "show_discount": scfg.rcpt_show_discount,
            "show_tax_breakdown": scfg.rcpt_show_tax,
            "show_amount_received": scfg.rcpt_show_payment,
            "show_change": scfg.rcpt_show_change,
        },
        invoice_config={
            **DEFAULT_INVOICE_CONFIG,
            "primary_color": scfg.primary_color or "#4f46e5",
            "secondary_color": scfg.secondary_color or "#0f172a",
            "header_text": scfg.invoice_header,
            "footer_text": scfg.invoice_footer,
            "terms_text": scfg.invoice_terms,
            "show_logo": scfg.inv_show_logo,
            "show_gstin": scfg.inv_show_gstin,
            "show_billing_address": scfg.inv_show_customer,
            "show_hsn": scfg.inv_show_hsn,
            "show_total_tax": scfg.inv_show_tax_breakdown,
            "show_discount": scfg.inv_show_discount,
            "show_payment_details": scfg.inv_show_payment,
        },
        branding_config={
            **DEFAULT_BRANDING,
            "primary_color": scfg.primary_color or "#4f46e5",
            "secondary_color": scfg.secondary_color or "#0f172a",
        },
    )


def _seed_store_whatsapp_defaults(shop, store=None):
    rows = {
        t.category: t
        for t in WhatsAppMessageTemplate.objects.filter(shop=shop, store=store)
    }
    missing = [
        WhatsAppMessageTemplate(
            shop=shop,
            store=store,
            category=cat,
            title=label,
            body=DEFAULT_WHATSAPP_TEMPLATES.get(cat, ""),
            is_enabled=True,
            trigger_mode="manual",
        )
        for cat, label, _desc in WHATSAPP_CATEGORIES
        if cat not in rows
    ]
    if missing:
        WhatsAppMessageTemplate.objects.bulk_create(missing, ignore_conflicts=True)
    for cat, row in rows.items():
        if row.body in LEGACY_DEFAULT_WHATSAPP_BODIES:
            row.body = DEFAULT_WHATSAPP_TEMPLATES.get(cat, row.body)
            row.save(update_fields=["body", "updated_at"])


def get_effective_doc_config(shop, store=None) -> dict:
    """Return cached resolved receipt/invoice/quotation/branding/WhatsApp settings for a tenant/branch."""
    if store is None:
        store = Store.for_shop(shop)
    key = _doc_cache_key(shop.pk, store.pk if store else None)
    cached = cache.get(key)
    if cached is not None:
        return cached

    scfg = StoreSettings.for_store(store)
    shop_cfg = ShopSettings.for_shop(shop)
    doc = DocumentCustomization.objects.filter(shop=shop, store=store).first()
    if doc is None:
        doc = DocumentCustomization.objects.filter(shop=shop, store__isnull=True).first()

    # Branding identity stays scoped to the target store unless overridden for this exact store
    is_store_doc = bool(doc and doc.store_id == (store.pk if store else None))
    raw_branding = (doc.branding_config if doc else {}) or {}
    branding = sanitize_branding_config(raw_branding)
    wa_meta_raw = (raw_branding.get("wa_meta") if is_store_doc and isinstance(raw_branding, dict) else {}) or {}
    wa_meta = {
        "store_name_override": clean_text(wa_meta_raw.get("store_name_override"), max_len=150),
        "store_phone_override": clean_text(wa_meta_raw.get("store_phone_override"), max_len=30),
        "store_website_override": clean_text(wa_meta_raw.get("store_website_override"), max_len=180),
        "categories": wa_meta_raw.get("categories") if isinstance(wa_meta_raw.get("categories"), dict) else {},
    }
    logo_url = ""
    if is_store_doc and doc.custom_logo:
        logo_url = doc.custom_logo.url
    elif store and store.logo:
        logo_url = store.logo.url

    resolved_identity = {
        "business_name": (branding["business_name"] if is_store_doc else "") or scfg.display_name or store.name or shop.name,
        "legal_name": scfg.legal_name or (branding["business_name"] if is_store_doc else "") or store.name or shop.name,
        "address": (branding["address"] if is_store_doc else "") or store.address or shop.address or "",
        "phone": (branding["phone"] if is_store_doc else "") or store.phone or shop.phone or "",
        "email": (branding["email"] if is_store_doc else "") or store.email or shop.email or "",
        "gstin": (branding["gstin"] if is_store_doc else "") or store.gst_no or shop.gst_no or "",
        "website": (branding["website"] if is_store_doc else "") or store.website or "",
        "branch_label": (branding["branch_label"] if is_store_doc else "") or store.name or "",
        "logo_url": logo_url,
    }

    if doc and doc.enable_receipt_customization:
        receipt = sanitize_receipt_config(doc.receipt_config)
    else:
        receipt = sanitize_receipt_config({
            "width": scfg.receipt_width,
            "show_logo": scfg.rcpt_show_logo,
            "show_name": scfg.rcpt_show_name,
            "show_address": scfg.rcpt_show_address,
            "show_contact": scfg.rcpt_show_phone,
            "show_gstin": scfg.rcpt_show_gstin,
            "header_text": scfg.receipt_header,
            "footer_text": scfg.receipt_footer,
            "thank_you_message": scfg.receipt_thank_you,
            "show_barcode": scfg.rcpt_show_barcode,
            "show_cashier": scfg.rcpt_show_cashier,
            "show_customer_name": scfg.rcpt_show_customer,
            "show_sku": scfg.rcpt_show_sku,
            "show_discount": scfg.rcpt_show_discount,
            "show_tax_breakdown": scfg.rcpt_show_tax,
            "show_amount_received": scfg.rcpt_show_payment,
            "show_change": scfg.rcpt_show_change,
        })

    if doc and doc.enable_invoice_customization:
        invoice = sanitize_invoice_config(doc.invoice_config)
    else:
        invoice = sanitize_invoice_config({
            "primary_color": scfg.primary_color or "#4f46e5",
            "secondary_color": scfg.secondary_color or "#0f172a",
            "header_text": scfg.invoice_header,
            "footer_text": scfg.invoice_footer,
            "terms_text": scfg.invoice_terms,
            "show_logo": scfg.inv_show_logo,
            "show_gstin": scfg.inv_show_gstin,
            "show_billing_address": scfg.inv_show_customer,
            "show_hsn": scfg.inv_show_hsn,
            "show_total_tax": scfg.inv_show_tax_breakdown,
            "show_discount": scfg.inv_show_discount,
            "show_payment_details": scfg.inv_show_payment,
        })

    quotation = sanitize_quotation_config(doc.quotation_config if (doc and doc.enable_quotation_customization) else {})

    wa_map = {}
    if not doc or doc.enable_whatsapp_customization:
        rows = WhatsAppMessageTemplate.objects.filter(shop=shop, store=store)
        if not rows.exists():
            rows = WhatsAppMessageTemplate.objects.filter(shop=shop, store__isnull=True)
        for t in rows:
            body_txt = DEFAULT_WHATSAPP_TEMPLATES.get(t.category, t.body) if t.body in LEGACY_DEFAULT_WHATSAPP_BODIES else t.body
            wa_map[t.category] = {
                "category": t.category,
                "title": t.title,
                "body": body_txt,
                "is_enabled": t.is_enabled,
                "trigger_mode": t.trigger_mode,
            }

    for cat, label, _desc in WHATSAPP_CATEGORIES:
        if cat not in wa_map:
            wa_map[cat] = {
                "category": cat,
                "title": label,
                "body": DEFAULT_WHATSAPP_TEMPLATES.get(cat, ""),
                "is_enabled": True,
                "trigger_mode": "manual",
            }

    result = {
        "flags": {
            "receipt": doc.enable_receipt_customization if doc else True,
            "invoice": doc.enable_invoice_customization if doc else True,
            "quotation": doc.enable_quotation_customization if doc else True,
            "whatsapp": doc.enable_whatsapp_customization if doc else True,
        },
        "whatsapp_enabled": bool(shop_cfg.whatsapp_enabled),
        "whatsapp_business_phone": shop_cfg.whatsapp_business_phone or "",
        "wa_delivery_mode": shop_cfg.wa_delivery_mode or "web_direct",
        "wa_cloud_ready": bool(
            shop_cfg.wa_delivery_mode == "cloud_api"
            and (shop_cfg.wa_cloud_phone_id or "").strip()
            and (shop_cfg.wa_cloud_access_token or "").strip()
        ),
        "branding": branding,
        "identity": resolved_identity,
        "wa_meta": wa_meta,
        "receipt": receipt,
        "invoice": invoice,
        "quotation": quotation,
        "whatsapp": wa_map,
    }
    cache.set(key, result, DOC_CACHE_TTL)
    return result


def build_whatsapp_share_url(phone: str, message: str, mode: str = "web_direct") -> str:
    digits = "".join(ch for ch in (phone or "") if ch.isdigit())
    if len(digits) == 10:
        digits = "91" + digits
    text = quote(message or "")
    if mode == "desktop_app":
        return f"whatsapp://send?phone={digits}&text={text}" if digits else f"whatsapp://send?text={text}"
    if mode == "wa_me":
        return f"https://wa.me/{digits}?text={text}" if digits else f"https://wa.me/?text={text}"
    # Default: web_direct skips the wa.me landing screen and opens WhatsApp Web chat directly
    return f"https://web.whatsapp.com/send/?phone={digits}&text={text}" if digits else f"https://web.whatsapp.com/send/?text={text}"


def send_whatsapp_cloud_message(shop, phone: str, message_text: str) -> tuple[bool, str]:
    """Send a direct WhatsApp message via official Meta WhatsApp Business Cloud API without opening any UI page."""
    import json
    import urllib.error
    import urllib.request

    cfg = ShopSettings.for_shop(shop)
    phone_id = (cfg.wa_cloud_phone_id or "").strip()
    token = (cfg.wa_cloud_access_token or "").strip()
    if not phone_id or not token:
        return False, "Meta WhatsApp Cloud API Phone Number ID and Access Token are not configured in Settings → Integrations."

    digits = "".join(ch for ch in (phone or "") if ch.isdigit())
    if len(digits) == 10:
        digits = "91" + digits
    if len(digits) < 10:
        return False, "Valid recipient WhatsApp number is required."

    url = f"https://graph.facebook.com/v21.0/{phone_id}/messages"
    payload = json.dumps({
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": digits,
        "type": "text",
        "text": {"preview_url": True, "body": message_text},
    }).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read().decode("utf-8", "replace")
            data = json.loads(raw or "{}")
            msg_id = ((data.get("messages") or [{}])[0]).get("id") or "sent"
            return True, str(msg_id)
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", "replace") if exc.fp else str(exc)
        try:
            err_msg = (json.loads(err_body).get("error") or {}).get("message") or err_body
        except Exception:
            err_msg = err_body or f"HTTP {exc.code}"
        return False, str(err_msg)[:240]
    except Exception as exc:
        return False, f"Network error contacting WhatsApp Cloud API: {exc}"


def _build_sale_items_breakdown(sale_items) -> str:
    from decimal import Decimal
    lines = []
    for it in sale_items:
        q = f"{it.qty.normalize():f}".rstrip("0").rstrip(".") or "0"
        gross = (it.qty * it.price).quantize(Decimal("0.01"))
        disc = (it.discount_amount or Decimal("0.00")).quantize(Decimal("0.01"))
        net = max(Decimal("0.00"), gross - disc).quantize(Decimal("0.01"))
        mrp = getattr(it.product, "mrp", None)
        if disc > 0 and gross > 0:
            pct = (disc / gross * Decimal("100")).quantize(Decimal("0.01"))
            lines.append(f"{it.product.name}\n{q}x ₹{it.price:.2f} (-{pct:.2f}%)  =  ₹{net:.2f}")
        elif mrp and mrp > it.price and mrp > 0:
            pct = ((mrp - it.price) / mrp * Decimal("100")).quantize(Decimal("0.01"))
            lines.append(f"{it.product.name}\n{q}x ₹{mrp:.2f} (-{pct:.2f}%)  =  ₹{net:.2f}")
        else:
            lines.append(f"{it.product.name}\n{q}x ₹{it.price:.2f}  =  ₹{net:.2f}")
    return "\n".join(lines)


def render_sale_whatsapp_message(
    sale, *, category: str = "sales_bill", store=None, fallback_text: str = "", request=None, received=None, change=None
) -> tuple[str, str, dict]:
    """Render customized WhatsApp message & wa.me link for a Sale without changing financial records."""
    from decimal import Decimal
    store = store or sale.store or Store.for_shop(sale.shop)
    cfg = get_effective_doc_config(sale.shop, store)
    wa_tpl = cfg["whatsapp"].get(category)
    if not cfg["flags"]["whatsapp"] or not wa_tpl or not wa_tpl.get("is_enabled"):
        msg = fallback_text
    else:
        ident = cfg["identity"]
        wa_meta = cfg.get("wa_meta") or {}
        store_name = wa_meta.get("store_name_override") or ident["business_name"]
        store_phone = wa_meta.get("store_phone_override") or ident["phone"]
        store_website = wa_meta.get("store_website_override") or ident.get("website") or ""
        store_addr = ident["address"].replace("\n", ", ")

        hdr_lines = [store_name]
        if ident["address"]:
            hdr_lines.append(ident["address"].strip())
        if store and getattr(store, "city", ""):
            if store.city.lower() not in (ident["address"] or "").lower():
                hdr_lines.append(store.city.strip())
        if store and getattr(store, "country", ""):
            if store.country.lower() not in (ident["address"] or "").lower():
                hdr_lines.append(store.country.strip())
        if store_phone:
            hdr_lines.append(f"Phone: {store_phone}")
        if store_website:
            hdr_lines.append(store_website)
        store_header = "\n".join(hdr_lines)

        _mode_labels = {
            "cash": "Cash", "upi": "UPI", "card": "Card", "cheque": "Cheque",
            "bank_transfer": "Bank Transfer", "wallet": "Wallet", "credit": "Credit", "other": "Other",
        }
        payments = list(sale.payments.all())
        method = " + ".join(p.mode.upper() for p in payments) if payments else ("CREDIT" if sale.due_amount > 0 else "CASH")
        pay_lines = [
            f"{_mode_labels.get((p.mode or '').lower(), (p.mode or 'Cash').title())}: ₹{p.amount:.2f}"
            for p in payments
        ]
        if sale.due_amount > 0:
            pay_lines.append(f"Balance Due: ₹{sale.due_amount:.2f}")
        payment_breakdown = "\n".join(pay_lines) or f"Paid: ₹{sale.paid_amount:.2f}"

        sale_items = list(sale.items.all())
        item_names = ", ".join(it.product.name for it in sale_items[:5])
        paid_val = Decimal(str(received)) if received is not None else sum((p.amount for p in payments), sale.paid_amount if not payments else Decimal("0.00"))
        if change is not None:
            change_val = max(Decimal("0.00"), Decimal(str(change)))
        else:
            change_val = max(Decimal("0.00"), paid_val - sale.total)

        if sale.due_amount <= 0:
            pay_status = "Paid"
        elif sale.paid_amount > 0:
            pay_status = "Partially Paid"
        else:
            pay_status = "Pending / Credit"
        pdf_path = reverse("sale_invoice_pdf", args=[sale.pk])
        inv_link = request.build_absolute_uri(pdf_path) if request is not None else pdf_path
        cashier = (sale.user.get_full_name() or sale.user.username) if sale.user_id else ""
        date_fmt = "%d-%m-%Y %H:%M" if category == "sales_bill" else "%d %b %Y, %I:%M %p"
        ctx = {
            "store_name": store_name,
            "store_phone": store_phone,
            "store_address": store_addr,
            "store_website": store_website,
            "store_header": store_header,
            "cashier_name": cashier,
            "customer_name": sale.customer.name if sale.customer else "Valued Customer",
            "business_name": store_name,
            "invoice_number": sale.invoice_no,
            "invoice_date": timezone.localtime(sale.created_at).strftime(date_fmt),
            "items_breakdown": _build_sale_items_breakdown(sale_items),
            "items_count": str(len(sale_items)),
            "subtotal": f"{(sale.subtotal - sale.discount):.2f}",
            "total_amount": f"{sale.total:.2f}",
            "discount": f"{sale.discount:.2f}",
            "invoice_total": f"{sale.total:.2f}",
            "payment_breakdown": payment_breakdown,
            "paid_amount": f"{paid_val:.2f}",
            "change_amount": f"{change_val:.2f}",
            "balance_due": f"{sale.due_amount:.2f}",
            "balance_amount": f"{sale.due_amount:.2f}",
            "payment_status": pay_status,
            "payment_method": method,
            "invoice_link": inv_link,
            "order_number": sale.invoice_no,
            "order_status": "Voided" if sale.is_void else "Completed",
            "product_names": item_names or "Items",
            "business_phone": store_phone,
            "business_address": store_addr,
        }
        msg = render_whatsapp_template(wa_tpl["body"], ctx)
        msg = re.sub(r"\n{3,}", "\n\n", msg)
    cust_phone = sale.customer.phone if sale.customer else ""
    url = build_whatsapp_share_url(cust_phone, msg, mode=cfg.get("wa_delivery_mode", "web_direct"))
    return msg, url, wa_tpl or {}


def render_customer_whatsapp_message(customer, *, shop, store=None, category: str = "due_reminder", paid_amount=None, payment_mode: str = "") -> tuple[str, str]:
    store = store or Store.for_shop(shop)
    cfg = get_effective_doc_config(shop, store)
    wa_tpl = cfg["whatsapp"].get(category) or {}
    ident = cfg["identity"]
    wa_meta = cfg.get("wa_meta") or {}
    store_name = wa_meta.get("store_name_override") or ident["business_name"]
    store_phone = wa_meta.get("store_phone_override") or ident["phone"]
    store_addr = ident["address"].replace("\n", ", ")
    ctx = {
        "store_name": store_name,
        "store_phone": store_phone,
        "store_address": store_addr,
        "customer_name": customer.name,
        "business_name": store_name,
        "invoice_number": "",
        "invoice_date": timezone.localtime(timezone.now()).strftime("%d %b %Y"),
        "total_amount": f"{customer.credit_balance:.2f}",
        "discount": "0.00",
        "invoice_total": f"{customer.credit_balance:.2f}",
        "paid_amount": f"{paid_amount:.2f}" if paid_amount is not None else "0.00",
        "balance_due": f"{customer.credit_balance:.2f}",
        "balance_amount": f"{customer.credit_balance:.2f}",
        "payment_status": "Paid" if customer.credit_balance <= 0 else "Pending / Due",
        "payment_method": (payment_mode or "Cash").upper(),
        "invoice_link": "",
        "business_phone": store_phone,
        "business_address": store_addr,
    }
    body = wa_tpl.get("body") if (cfg["flags"]["whatsapp"] and wa_tpl.get("is_enabled", True)) else DEFAULT_WHATSAPP_TEMPLATES.get(category, "")
    msg = render_whatsapp_template(body, ctx)
    return msg, build_whatsapp_share_url(customer.phone, msg, mode=cfg.get("wa_delivery_mode", "web_direct"))
