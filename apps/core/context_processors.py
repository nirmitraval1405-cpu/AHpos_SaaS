from django.urls import reverse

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
]


def navigation(request):
    if not request.user.is_authenticated:
        return {}
    current = request.resolver_match.url_name if request.resolver_match else None
    if current == "report_detail":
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
    shop_settings = getattr(request, "shop_settings", None)
    active_store = getattr(request, "active_store", None)
    store_settings = getattr(request, "store_settings", None)

    if getattr(request, "shop", None) is not None:
        if shop_settings is None:
            shop_settings = ShopSettings.for_shop(request.shop)
        if active_store is None:
            active_store = Store.for_shop(request.shop)
        if store_settings is None:
            store_settings = StoreSettings.for_store(active_store)

    can_switch = request.user.can_access_all_branches() if request.user.is_authenticated else False
    alerts = build_in_app_alerts(request.shop, shop_settings, store=active_store) if (getattr(request, "shop", None) and shop_settings) else []
    if getattr(request, "shop", None):
        if can_switch:
            shop_stores = list(Store.objects.filter(shop=request.shop, is_active=True))
        else:
            shop_stores = [active_store] if active_store else []
    else:
        shop_stores = []

    inv_items = []
    for label, name, mod, qs in INVENTORY_CHILDREN:
        if mod and not perms.get(mod):
            continue
        inv_items.append({
            "label": label,
            "url": reverse(name) + qs,
            "active": name == active_group and (not qs or request.GET.get("tab") == "low"),
        })

    nav_items = []
    for label, icon, name, mod, qs in NAV:
        if mod is not None and not perms.get(mod):
            continue
        item = {
            "label": label,
            "icon": icon,
            "url": (reverse(name) + qs) if name else "#",
            "active": name is not None and name == active_group,
            "children": [],
        }
        nav_items.append(item)
        if label == "Products" and inv_items:
            nav_items.append({
                "label": "Inventory",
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
        "can_switch_branches": can_switch,
        "impersonation_session": getattr(request, "impersonation_session", None),
        "is_platform_admin": request.user.is_platform_admin() if hasattr(request.user, "is_platform_admin") else False,
        "shop_stores": shop_stores,
        "in_app_alerts": alerts,
        "user_perms": perms,
    }
