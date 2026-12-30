from apps.tenants.models import Store
from .models import ShopSubscription
from .permissions import PlanLimitError

FEATURE_DESCRIPTIONS = {
    "multi_store": "Manage multiple store branches with isolated configurations.",
    "advanced_inventory": "Enable expiry tracking, batch numbers, serial numbers, and adjustment approvals.",
    "advanced_customization": "Customize POS brand colors, theme presets, and layout modes.",
    "custom_integrations": "Connect custom payment gateways and webhook endpoints.",
    "barcode_bulk": "Bulk print labels and bulk generate barcodes for multiple products.",
    "barcode_pdf": "Download vector PDF barcode & price tag sheets.",
    "barcode_templates": "Save and manage custom store barcode label templates.",
    "cash_audit": "Monitor all cashiers, review shift variances, and export CSV/PDF cash audit reports.",
    "cash_reopen": "Reopen closed cash shifts and adjust opening cash floats with full audit history.",
    "advanced_filters": "Multi-facet inventory filters (supplier, type, price range, GST, status) and custom column views.",
    "product_bulk_ops": "Bulk price, discount, GST, HSN, category, brand, and stock adjustments.",
    "advanced_import_export": "Excel (.xlsx) import/export, custom column mapping, and update/upsert modes.",
    "product_pdf_export": "Export custom product catalogs as branded PDF reports.",
    "product_activity": "Track detailed product change history, stock audits, and price changes.",
    "product_duplicate_finder": "Scan catalog for duplicate names, SKUs, and barcodes.",
    "product_merge": "Merge duplicate products while preserving sales, purchase, and stock history.",
    "product_maintenance": "Run inventory diagnostics (missing SKU/barcode, validation checks, inactive reports).",
    "inventory_valuation": "Full cost vs retail inventory valuation and margin breakdown.",
    "product_purge": "Permanently purge unused soft-deleted products.",
}


def _active_override(shop):
    from apps.platform_admin.models import SubscriptionOverride
    return SubscriptionOverride.active_for_shop(shop)


def effective_plan_and_limits(shop) -> dict:
    sub = ShopSubscription.for_shop(shop)
    ov = _active_override(shop)
    plan = ov.override_plan if (ov and ov.override_plan) else sub.plan
    feats = {key: bool((plan.entitlements or {}).get(key, False)) for key in FEATURE_DESCRIPTIONS}
    if ov and isinstance(ov.feature_overrides, dict):
        for k, v in ov.feature_overrides.items():
            if k in feats:
                feats[k] = bool(v)
    return {
        "subscription": sub,
        "override": ov,
        "plan": plan,
        "max_users": plan.max_users + (ov.extra_users if ov else 0),
        "max_products": plan.max_products + (ov.extra_products if ov else 0),
        "max_stores": plan.max_stores + (ov.extra_stores if ov else 0),
        "features": feats,
    }


def shop_entitlements(shop) -> dict:
    eff = effective_plan_and_limits(shop)
    sub = eff["subscription"]
    return {
        "plan_name": eff["plan"].name,
        "status": sub.status,
        "max_stores": eff["max_stores"],
        "features": eff["features"],
    }


def has_entitlement(shop, feature: str) -> bool:
    if not getattr(shop, "is_active", True):
        return False
    eff = effective_plan_and_limits(shop)
    if eff["subscription"].status in (ShopSubscription.Status.CANCELED, ShopSubscription.Status.SUSPENDED):
        return False
    return bool(eff["features"].get(feature, False))


def require_entitlement(shop, feature: str):
    if not has_entitlement(shop, feature):
        desc = FEATURE_DESCRIPTIONS.get(feature, "This feature")
        raise PlanLimitError(f"Your current plan does not include: {desc} Please upgrade your plan.")


def check_store_limit(shop):
    eff = effective_plan_and_limits(shop)
    sub = eff["subscription"]
    if sub.status in (ShopSubscription.Status.CANCELED, ShopSubscription.Status.SUSPENDED) or not shop.is_active:
        raise PlanLimitError("Your subscription is canceled or suspended. Reactivate a plan to add stores.")
    count = Store.objects.filter(shop=shop, is_active=True).count()
    if count >= eff["max_stores"]:
        raise PlanLimitError(
            f"Store limit reached ({count}/{eff['max_stores']} stores on {eff['plan'].name}). Upgrade your plan to add another branch."
        )
