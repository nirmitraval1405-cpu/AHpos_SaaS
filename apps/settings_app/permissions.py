from django.core.exceptions import PermissionDenied

from apps.accounts.models import User
from apps.catalog.models import Product
from .models import ShopSubscription


class PlanLimitError(Exception):
    pass


def require_module(request, module: str):
    if getattr(request, "shop", None) is None:
        raise PermissionDenied("No shop linked to this account.")
    if not request.user.has_module_perm(module):
        raise PermissionDenied("You do not have permission to access this section.")


def require_owner(request):
    if getattr(request, "shop", None) is None or request.user.role != User.Role.OWNER:
        raise PermissionDenied("Only the business owner can perform this action.")


def check_plan_limit(shop, resource: str):
    from .entitlements import effective_plan_and_limits

    eff = effective_plan_and_limits(shop)
    sub = eff["subscription"]
    if sub.status in (ShopSubscription.Status.CANCELED, ShopSubscription.Status.SUSPENDED) or not shop.is_active:
        raise PlanLimitError("Your subscription is canceled or suspended. Reactivate a plan in Settings → Subscription & Billing.")
    if resource == "users":
        active_users = User.objects.filter(shop=shop, is_active=True).count()
        max_u = eff["max_users"]
        if active_users >= max_u:
            raise PlanLimitError(
                f"Plan limit reached ({active_users}/{max_u} active users on {eff['plan'].name}). Upgrade your plan to add more users."
            )
    elif resource == "products":
        total_products = Product.objects.filter(shop=shop).count()
        max_p = eff["max_products"]
        if total_products >= max_p:
            raise PlanLimitError(
                f"Plan limit reached ({total_products}/{max_p} products on {eff['plan'].name}). Upgrade your plan to add more products."
            )
