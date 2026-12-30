from decimal import Decimal
import json
import time

from django.contrib.sessions.models import Session
from django.core.cache import cache
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from apps.catalog.models import Category, Product
from apps.parties.models import Customer, Supplier
from apps.purchases.models import Purchase
from apps.sales.models import Sale
from .models import BackupExportLog, LoginHistory, ShopSettings, ShopSubscription, UserSession


def client_ip(request) -> str:
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
    if forwarded:
        return forwarded.split(",")[0].strip()[:45]
    return (request.META.get("REMOTE_ADDR") or "")[:45]


def device_label(ua: str) -> str:
    u = ua.lower()
    os_name = "Windows" if "windows" in u else "macOS" if "mac" in u else "Android" if "android" in u else "iOS" if "iphone" in u or "ipad" in u else "Linux" if "linux" in u else "Device"
    browser = "Edge" if "edg" in u else "Chrome" if "chrome" in u else "Firefox" if "firefox" in u else "Safari" if "safari" in u else "Browser"
    return f"{browser} on {os_name}"


def record_login_event(request, *, user=None, username="", status="success", note=""):
    shop = getattr(user, "shop", None) if user else getattr(request, "shop", None)
    ua = (request.META.get("HTTP_USER_AGENT") or "")[:255]
    LoginHistory.objects.create(
        shop=shop,
        user=user,
        username=(username or (user.username if user else ""))[:150],
        ip_address=client_ip(request),
        user_agent=ua,
        status=status,
        note=note[:200],
    )


def track_session(request, user):
    if not request.session.session_key:
        request.session.save()
    key = request.session.session_key
    ua = (request.META.get("HTTP_USER_AGENT") or "")[:255]
    UserSession.objects.update_or_create(
        session_key=key,
        defaults={
            "user": user,
            "ip_address": client_ip(request),
            "user_agent": ua,
            "device_label": device_label(ua),
        },
    )


def revoke_session(user, session_key: str):
    UserSession.objects.filter(user=user, session_key=session_key).delete()
    Session.objects.filter(session_key=session_key).delete()


def revoke_other_sessions(user, keep_key: str | None = None):
    qs = UserSession.objects.filter(user=user)
    if keep_key:
        qs = qs.exclude(session_key=keep_key)
    keys = list(qs.values_list("session_key", flat=True))
    qs.delete()
    if keys:
        Session.objects.filter(session_key__in=keys).delete()


def export_business_json(shop, user=None) -> dict:
    settings_obj = ShopSettings.for_shop(shop)
    categories = list(Category.objects.filter(shop=shop).values("id", "name"))
    products = list(
        Product.objects.filter(shop=shop).values(
            "id", "category_id", "name", "sku", "barcode", "mrp", "cost_price",
            "sell_price", "gst_rate", "hsn_code", "woo_tax_class", "reorder_level",
        )
    )
    customers = list(
        Customer.objects.filter(shop=shop).values(
            "id", "code", "name", "phone", "email", "tax_number",
            "address", "shipping_address", "city", "country", "notes", "is_active",
        )
    )
    suppliers = list(
        Supplier.objects.filter(shop=shop).values(
            "id", "code", "name", "phone", "email", "tax_number",
            "address", "shipping_address", "city", "country", "notes", "is_active",
        )
    )
    sales = list(
        Sale.objects.filter(shop=shop).values(
            "id", "invoice_no", "customer_id", "subtotal", "discount", "tax",
            "total", "note", "is_void", "created_at",
        )
    )
    purchases = list(
        Purchase.objects.filter(shop=shop).values("id", "supplier_id", "bill_no", "date", "total")
    )
    total_records = len(categories) + len(products) + len(customers) + len(suppliers) + len(sales) + len(purchases)
    BackupExportLog.objects.create(shop=shop, user=user, kind="full_json", record_count=total_records)
    return {
        "schema_version": 1,
        "exported_at": timezone.now().isoformat(),
        "shop": {
            "name": shop.name,
            "email": shop.email,
            "phone": shop.phone,
            "gst_no": shop.gst_no,
            "address": shop.address,
        },
        "settings": {
            "language": settings_obj.language,
            "time_zone": settings_obj.time_zone,
            "date_format": settings_obj.date_format,
            "currency_code": settings_obj.currency_code,
            "currency_symbol": settings_obj.currency_symbol,
            "number_format": settings_obj.number_format,
            "default_landing_page": settings_obj.default_landing_page,
            "theme": settings_obj.theme,
        },
        "categories": categories,
        "products": products,
        "customers": customers,
        "suppliers": suppliers,
        "sales": sales,
        "purchases": purchases,
    }


@transaction.atomic
def restore_business_json(shop, raw_bytes: bytes, user=None) -> dict:
    try:
        payload = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("Invalid JSON backup file.") from exc
    if not isinstance(payload, dict) or payload.get("schema_version") != 1:
        raise ValueError("Unsupported backup format.")

    if isinstance(payload.get("shop"), dict):
        for field in ("name", "email", "phone", "gst_no", "address"):
            if field in payload["shop"]:
                setattr(shop, field, str(payload["shop"][field] or ""))
        shop.save()

    if isinstance(payload.get("settings"), dict):
        s = ShopSettings.for_shop(shop)
        for field in (
            "language", "time_zone", "date_format", "currency_code",
            "currency_symbol", "number_format", "default_landing_page", "theme",
        ):
            if field in payload["settings"]:
                setattr(s, field, payload["settings"][field])
        s.save()

    cat_map = {}
    restored = {"categories": 0, "products": 0, "customers": 0, "suppliers": 0}
    for row in payload.get("categories", []):
        name = (row.get("name") or "").strip()
        if not name:
            continue
        cat, created = Category.objects.get_or_create(shop=shop, name=name)
        if "id" in row:
            cat_map[row["id"]] = cat
        if created:
            restored["categories"] += 1

    for row in payload.get("products", []):
        sku = (row.get("sku") or "").strip()
        name = (row.get("name") or "").strip()
        if not sku or not name:
            continue
        defaults = {
            "name": name,
            "barcode": row.get("barcode") or "",
            "category": cat_map.get(row.get("category_id")),
            "mrp": Decimal(str(row["mrp"])) if row.get("mrp") not in (None, "") else None,
            "cost_price": Decimal(str(row.get("cost_price") or "0")),
            "sell_price": Decimal(str(row.get("sell_price") or "0")),
            "gst_rate": Decimal(str(row.get("gst_rate") or "0")),
            "hsn_code": row.get("hsn_code") or "",
            "woo_tax_class": row.get("woo_tax_class") or "",
            "reorder_level": Decimal(str(row.get("reorder_level") or "5")),
        }
        Product.objects.update_or_create(shop=shop, sku=sku, defaults=defaults)
        restored["products"] += 1

    for model, key in ((Customer, "customers"), (Supplier, "suppliers")):
        for row in payload.get(key, []):
            name = (row.get("name") or "").strip()
            if not name:
                continue
            code = (row.get("code") or "").strip()
            defaults = {
                "name": name,
                "phone": row.get("phone") or "",
                "email": row.get("email") or "",
                "tax_number": row.get("tax_number") or "",
                "address": row.get("address") or "",
                "shipping_address": row.get("shipping_address") or "",
                "city": row.get("city") or "",
                "country": row.get("country") or "India",
                "notes": row.get("notes") or "",
                "is_active": bool(row.get("is_active", True)),
            }
            if code:
                model.objects.update_or_create(shop=shop, code=code, defaults=defaults)
            else:
                model.objects.create(shop=shop, **defaults)
            restored[key] += 1

    BackupExportLog.objects.create(
        shop=shop, user=user, kind="restore_json", record_count=sum(restored.values())
    )
    return restored


ALERTS_CACHE_TTL = 60


def _alerts_version_key(shop_id: int) -> str:
    return f"ahpos:alerts:ver:shop:{shop_id}"


def _alerts_active_marker_key(shop_id: int) -> str:
    return f"ahpos:alerts:active:shop:{shop_id}"


def _alerts_cache_key(shop_id: int, store_id, today_str: str, ver: int, prefs_sig: str) -> str:
    return f"ahpos:alerts:shop:{shop_id}:store:{store_id or 'all'}:{today_str}:v{ver}:{prefs_sig}"


def invalidate_alerts_for_shop(shop_id, *, force: bool = False):
    """Invalidate cached alerts for a shop without thrashing during bulk writes."""
    if not shop_id:
        return
    marker_key = _alerts_active_marker_key(shop_id)
    if not force and cache.get(marker_key) is None:
        return
    cache.delete(marker_key)
    ver_key = _alerts_version_key(shop_id)
    cur = cache.get(ver_key)
    new_ver = (cur + 1) if isinstance(cur, int) else (int(time.time() * 1000) % 1_000_000_000 + 2)
    cache.set(ver_key, new_ver, timeout=86400)


def build_in_app_alerts(shop, settings_obj, store=None) -> list[dict]:
    if not settings_obj or not settings_obj.notify_in_app:
        return []

    today = timezone.localdate()
    prefs_sig = f"{int(settings_obj.notify_low_stock)}{int(settings_obj.notify_new_order)}{int(settings_obj.notify_subscription)}"
    ver_key = _alerts_version_key(shop.pk)
    ver = cache.get(ver_key)
    if ver is None:
        ver = 1
        cache.set(ver_key, ver, timeout=86400)

    store_id = store.pk if store is not None else None
    cache_key = _alerts_cache_key(shop.pk, store_id, today.isoformat(), ver, prefs_sig)
    cached = cache.get(cache_key)
    if cached is not None:
        return cached

    alerts = []
    if settings_obj.notify_low_stock:
        low_rows = list(
            Product.objects.filter(shop=shop, is_deleted=False, is_active=True)
            .for_store(store)
            .with_stock(store=store)
            .filter(stock__lte=F("reorder_level"))
            .order_by("stock")
            .values_list("name", "stock")
        )
        low_count = len(low_rows)
        if low_count:
            first_name, first_stock = low_rows[0]
            alerts.append({
                "title": f"{low_count} low-stock item{'s' if low_count != 1 else ''}",
                "detail": f"{first_name} is at {first_stock.normalize():f} units.",
                "url_name": "products",
                "tone": "amber",
            })
    if settings_obj.notify_new_order:
        from apps.tenants.models import Store
        sale_q = Store.scoped_q(store) if store is not None else Q()
        today_sales = Sale.objects.filter(sale_q, shop=shop, is_void=False, created_at__date=today).count()
        if today_sales:
            alerts.append({
                "title": f"{today_sales} sale{'s' if today_sales != 1 else ''} today",
                "detail": "View today's orders in Sales.",
                "url_name": "sales",
                "tone": "brand",
            })
    if settings_obj.notify_subscription:
        sub = ShopSubscription.for_shop(shop)
        if sub.status == ShopSubscription.Status.CANCELED:
            alerts.append({
                "title": "Subscription canceled",
                "detail": "Reactivate your plan in Settings → Subscription & Billing.",
                "url_name": "settings",
                "tone": "red",
            })

    cache.set(cache_key, alerts, timeout=ALERTS_CACHE_TTL)
    cache.set(_alerts_active_marker_key(shop.pk), 1, timeout=ALERTS_CACHE_TTL)
    return alerts
