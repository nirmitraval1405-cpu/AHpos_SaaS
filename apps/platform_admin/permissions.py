from functools import wraps
import time

from django.core.cache import cache
from django.core.exceptions import PermissionDenied
from django.http import JsonResponse
from django.shortcuts import redirect


def platform_admin_required(view_func):
    """Strict gate ensuring ONLY non-tenant platform superadmins can access /platform/."""
    @wraps(view_func)
    def _wrapped(request, *args, **kwargs):
        user = getattr(request, "user", None)
        if not user or not user.is_authenticated:
            return redirect("platform:login")
        if request.session.get("impersonation_token"):
            raise PermissionDenied("Exit tenant impersonation before accessing operator tools.")
        if not hasattr(user, "is_platform_admin") or not user.is_platform_admin():
            raise PermissionDenied("Platform operator privileges are required.")
        return view_func(request, *args, **kwargs)

    return _wrapped


def rate_limit_sensitive(prefix: str, *, limit: int = 20, window: int = 60):
    """Simple per-operator rate limiter for sensitive operator actions."""
    def _decorator(view_func):
        @wraps(view_func)
        def _wrapped(request, *args, **kwargs):
            uid = getattr(getattr(request, "user", None), "pk", None) or request.META.get("REMOTE_ADDR", "anon")
            bucket = int(time.time() // window)
            key = f"rl:{prefix}:{uid}:{bucket}"
            try:
                count = cache.get(key, 0) + 1
                cache.set(key, count, timeout=window + 5)
            except Exception:
                count = 1
            if count > limit:
                return JsonResponse({"error": "Rate limit exceeded. Please wait a moment."}, status=429)
            return view_func(request, *args, **kwargs)

        return _wrapped

    return _decorator
