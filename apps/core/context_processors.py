from django.urls import reverse

# (label, lucide icon name, url name; None = page not built yet)
NAV = [
    ("Dashboard", "layout-dashboard", "dashboard"),
    ("POS Terminal", "monitor", None),
    ("Products", "package", None),
    ("Inventory", "boxes", None),
    ("Customers", "users", None),
    ("Sales", "shopping-cart", None),
    ("Reports", "bar-chart-3", None),
    ("Staff & Roles", "shield-check", None),
    ("Settings", "settings", None),
]

def navigation(request):
    if not request.user.is_authenticated:
        return {}
    current = request.resolver_match.url_name if request.resolver_match else None
    return {"nav_items": [
        {"label": label, "icon": icon,
         "url": reverse(name) if name else "#",
         "active": name is not None and name == current}
        for label, icon, name in NAV
    ]}