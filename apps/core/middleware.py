from datetime import timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from django.http import HttpResponseForbidden, JsonResponse
from django.utils import timezone, translation

from apps.settings_app.models import ShopSettings, StoreSettings, UserSession
from apps.settings_app.services import track_session
from apps.tenants.models import Shop, Store


class TenantMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        user = getattr(request, "user", None)
        is_auth = bool(user and user.is_authenticated)
        request.shop = user.shop if is_auth else None
        request.shop_settings = None
        request.active_store = None
        request.store_settings = None
        request.impersonation_session = None

        path = request.path or ""
        imp_token = request.session.get("impersonation_token") if hasattr(request, "session") else None
        if imp_token and is_auth:
            from apps.platform_admin.models import ImpersonationSession
            from apps.platform_admin.services import exit_impersonation

            imp = ImpersonationSession.objects.select_related("shop", "operator").filter(token=imp_token).first()
            imp_shop_cfg = ShopSettings.for_shop(imp.shop) if imp is not None else None
            if imp is None or not imp.is_currently_active or not imp_shop_cfg.is_support_access_active():
                exit_impersonation(request)
                user = getattr(request, "user", None)
                is_auth = bool(user and user.is_authenticated)
                request.shop = user.shop if is_auth else None
            else:
                request.impersonation_session = imp
                bypass = path.startswith("/platform/support/exit/") or path.startswith("/accounts/logout/")
                if not bypass:
                    def _deny_imp(msg, blocked_tag):
                        logs = list(imp.actions_log or [])
                        logs.append({
                            "at": timezone.now().isoformat(),
                            "method": request.method,
                            "path": path[:180],
                            "blocked": blocked_tag,
                        })
                        imp.actions_log = logs[-100:]
                        imp.save(update_fields=["actions_log"])
                        if "application/json" in (request.META.get("HTTP_ACCEPT") or "") or request.headers.get("X-Requested-With") == "XMLHttpRequest":
                            return JsonResponse({"error": msg}, status=403)
                        return HttpResponseForbidden(msg)

                    is_export = (
                        "/backup/export/" in path
                        or "/ledger/export/" in path
                        or "/audit/export/" in path
                        or "/labels/pdf/" in path
                        or "/hsn/export-products/" in path
                        or "/products/export/" in path
                        or "/products/import/sample/" in path
                        or "/pdf/" in path
                        or request.GET.get("export") in ("csv", "json", "pdf", "xlsx")
                    )
                    if is_export:
                        return _deny_imp(
                            "Data exports and backups are disabled during support impersonation to protect client data.",
                            "export",
                        )

                    if not imp_shop_cfg.support_allow_financials and (
                        path.startswith("/reports/")
                        or path.startswith("/payables/")
                        or path.startswith("/cash/audit/")
                        or path.startswith("/gst/")
                    ):
                        return _deny_imp(
                            "Financial reports are hidden during this support session unless enabled by the store owner in Settings → Security.",
                            "financials_restricted",
                        )

                    if request.method not in ("GET", "HEAD", "OPTIONS") and not imp.allow_write:
                        return _deny_imp(
                            "Read-only support impersonation active: modifications are disabled.",
                            "write_blocked",
                        )

                    # Audit page views & permitted actions during support impersonation
                    if not path.startswith("/static/"):
                        logs = list(imp.actions_log or [])
                        logs.append({"at": timezone.now().isoformat(), "method": request.method, "path": path[:180]})
                        imp.actions_log = logs[-100:]
                        imp.save(update_fields=["actions_log"])

        if (
            request.shop is not None
            and not request.impersonation_session
            and not path.startswith("/platform/")
            and not path.startswith("/accounts/logout/")
            and (not request.shop.is_active or request.shop.suspended_at is not None)
        ):
            msg = f"Account suspended: {request.shop.suspension_reason or 'Please contact platform support.'}"
            if "application/json" in (request.META.get("HTTP_ACCEPT") or ""):
                return JsonResponse({"error": msg}, status=403)
            return HttpResponseForbidden(msg)

        activated = False
        lang_activated = False
        active_lang = "en"
        if request.shop is not None:
            now = timezone.now()
            if request.shop.last_active_at is None or (now - request.shop.last_active_at) > timedelta(minutes=5):
                Shop.objects.filter(pk=request.shop.pk).update(last_active_at=now)
                request.shop.last_active_at = now

            request.shop_settings = ShopSettings.for_shop(request.shop)
            active_lang = (request.shop_settings.language or "en").strip() or "en"
            translation.activate(active_lang)
            request.LANGUAGE_CODE = active_lang
            lang_activated = True

            if user.can_access_all_branches():
                store_id = request.session.get("active_store_id") if hasattr(request, "session") else None
                request.active_store = Store.for_shop(request.shop, store_id=store_id)
            else:
                request.active_store = Store.for_shop(request.shop, store_id=user.store_id)
            request.store_settings = StoreSettings.for_store(request.active_store)
            tz_name = request.store_settings.store_timezone or request.shop_settings.time_zone
            try:
                timezone.activate(ZoneInfo(tz_name))
                activated = True
            except ZoneInfoNotFoundError:
                pass

        if is_auth and request.session.session_key and not request.impersonation_session:
            if not UserSession.objects.filter(session_key=request.session.session_key).exists():
                track_session(request, user)
            else:
                UserSession.objects.filter(session_key=request.session.session_key).update(last_seen=timezone.now())

        try:
            response = self.get_response(request)
            if lang_activated:
                response["Content-Language"] = active_lang
            return response
        finally:
            if activated:
                timezone.deactivate()
            if lang_activated:
                translation.deactivate()

    def process_exception(self, request, exception):
        try:
            from apps.platform_admin.services import capture_error_log
            capture_error_log(exception, request=request, status_code=500, severity="critical")
        except Exception:
            pass
        return None
