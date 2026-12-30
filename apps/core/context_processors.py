from django.urls import reverse

from .i18n import RTL_LANGUAGES, get_ui_translations_json, translate_text
from apps.settings_app.models import ShopSettings, StoreSettings
from apps.settings_app.services import build_in_app_alerts
from apps.tenants.models import Store

# (label, lucide icon name, url name, required permission module or None, optional query)
NAV = [
    ("Dashboard", "layout-dashboard", "dashboard", None, ""),
    ("POS Terminal", "monitor", "pos", "sales", ""),
    ("Products", "package", "products", "products", ""),
    ("Customers", "users", "customers", "customers", ""),
    ("Sales", "shopping-cart", "sales", "sales", ""),
    ("Cash Shifts", "wallet", "cash_dashboard", "cash_management", ""),
    ("Reports", "bar-chart-3", "reports", "reports", ""),
    ("GST Compliance", "percent", "gst:overview", "gst_view", ""),
    ("Staff & Roles", "shield-check", "settings_users", "user_management", ""),
    ("Store Settings", "store", "store_settings", "settings", ""),
    ("Settings", "settings", "settings", None, ""),
    ("Suppliers", "truck", "suppliers", "suppliers", ""),
    ("Purchases", "clipboard-list", "purchases", "purchases", ""),
]

INVENTORY_CHILDREN = [
    ("Product List", "products", "products", ""),
    ("Categories", "category_add", "products", ""),
    ("Brands", "brands", "products", ""),
    ("Stock Management", "products", "inventory", "?tab=low"),
    ("Stock Adjustment", "products", "inventory", ""),
    ("Stock Transfers", "transfer_list", "inventory", ""),
    ("Barcode & Price Tags", "barcode_labels", "barcode_view", ""),
    ("Import / Export", "product_import", "product_import_export", ""),
    ("Maintenance & Valuation", "product_maintenance", "inventory", ""),
    ("Activity History", "product_activity", "products", ""),
]

LIGHTWEIGHT_URL_NAMES = frozenset({
    "pos_lookup",
    "global_search",
    "global_store_switch",
    "checkout",
    "sale_note",
    "sale_email",
    "sale_whatsapp_send",
    "sale_void",
    "label_barcode_svg",
    "label_search_products",
    "barcode_generate",
    "label_generate_barcodes",
    "label_update_barcode",
    "label_save_template",
    "label_export_pdf",
    "product_export",
    "product_import_sample",
    "product_batch_action",
    "product_toggle_active",
    "category_save",
    "category_delete",
    "category_toggle_hidden",
    "category_reorder",
    "transfer_store_stock",
    "supplier_ledger_export",
    "supplier_ledger_adjust",
    "purchase_return_approve",
    "purchase_toggle_lock",
    "cash_export_csv",
    "cash_export_pdf",
    "settings_save_general",
    "settings_save_account",
    "settings_change_password",
    "settings_save_notifications",
    "settings_save_integrations",
    "settings_rotate_keys",
    "settings_manage_user",
    "settings_security",
    "settings_billing",
    "settings_export",
    "settings_restore",
    "settings_support",
    "doc_custom_save",
    "doc_custom_reset",
    "doc_template_manage",
    "doc_whatsapp_save",
    "store_settings_save_section",
    "store_settings_reset_section",
    "store_settings_switch",
    "store_settings_branch_create",
    "customers_code_generate",
    "suppliers_code_generate",
    "sale_invoice_pdf",
    "validate_gstin",
    "export_products",
})

# Views whose HX-Request returns a fragment without base.html navigation.
HTMX_PARTIAL_URL_NAMES = frozenset({
    "products",
})


def _should_skip_navigation(request) -> bool:
    if getattr(request, "skip_nav_context", False):
        return True
    rm = getattr(request, "resolver_match", None)
    if rm is None:
        return False
    if rm.app_name == "platform":
        return True
    url_name = rm.url_name or ""
    if url_name in LIGHTWEIGHT_URL_NAMES:
        return True
    if (
        url_name in HTMX_PARTIAL_URL_NAMES
        and request.headers.get("HX-Request")
        and not request.headers.get("HX-Boosted")
    ):
        return True
    return False


def navigation(request):
    if not request.user.is_authenticated or _should_skip_navigation(request):
        return {}

    current = request.resolver_match.url_name if request.resolver_match else None
    app_ns = request.resolver_match.app_name if request.resolver_match else None
    if app_ns == "gst":
        active_group = "gst:overview"
    elif current == "report_detail":
        active_group = "reports"
    elif current and current.startswith("cash_"):
        active_group = "cash_dashboard"
    elif current == "settings_section":
        sec = request.resolver_match.kwargs.get("section")
        active_group = "settings_users" if sec == "users" else "settings"
    elif current == "store_settings_section":
        active_group = "store_settings"
    else:
        active_group = current

    perms = request.user.effective_permissions()
    shop = getattr(request, "shop", None)
    shop_settings = getattr(request, "shop_settings", None)
    active_store = getattr(request, "active_store", None)
    store_settings = getattr(request, "store_settings", None)

    if shop is not None:
        if shop_settings is None:
            shop_settings = ShopSettings.for_shop(shop)
        if active_store is None:
            active_store = Store.for_shop(shop)
        if store_settings is None:
            store_settings = StoreSettings.for_store(active_store)

    can_switch = request.user.can_access_all_branches()
    # POS terminal has a standalone header without global sidebar nav or bell alerts.
    is_pos_terminal = current == "pos"
    alerts = (
        build_in_app_alerts(shop, shop_settings, store=active_store)
        if (not is_pos_terminal and shop is not None and shop_settings is not None)
        else []
    )
    if shop is not None:
        if can_switch:
            shop_stores = list(Store.objects.filter(shop=shop, is_active=True))
        else:
            shop_stores = [active_store] if active_store else []
    else:
        shop_stores = []

    active_lang = (getattr(shop_settings, "language", None) or "en") if shop_settings else "en"
    nav_items = []
    if not is_pos_terminal:
        inv_items = []
        for label, name, mod, qs in INVENTORY_CHILDREN:
            if mod and not perms.get(mod):
                continue
            inv_items.append({
                "label": translate_text(label, active_lang),
                "url": reverse(name) + qs,
                "active": name == active_group and (not qs or request.GET.get("tab") == "low"),
            })

        for label, icon, name, mod, qs in NAV:
            if mod is not None and not perms.get(mod):
                continue
            item = {
                "label": translate_text(label, active_lang),
                "icon": icon,
                "url": (reverse(name) + qs) if name else "#",
                "active": name is not None and name == active_group,
                "children": [],
            }
            nav_items.append(item)
            if label == "Products" and inv_items:
                nav_items.append({
                    "label": translate_text("Inventory", active_lang),
                    "icon": "boxes",
                    "url": reverse("products"),
                    "active": active_group in ("barcode_labels", "category_add", "brands", "transfer_list", "transfer_create", "transfer_detail"),
                    "children": inv_items,
                })

    return {
        "nav_items": nav_items,
        "shop_settings": shop_settings,
        "active_store": active_store,
        "store_settings": store_settings,
        "active_language": active_lang,
        "is_rtl": active_lang in RTL_LANGUAGES,
        "ui_translations_json": get_ui_translations_json(active_lang),
        "can_switch_branches": can_switch,
        "impersonation_session": getattr(request, "impersonation_session", None),
        "is_platform_admin": request.user.is_platform_admin() if hasattr(request.user, "is_platform_admin") else False,
        "shop_stores": shop_stores,
        "in_app_alerts": alerts,
        "user_perms": perms,
    }
