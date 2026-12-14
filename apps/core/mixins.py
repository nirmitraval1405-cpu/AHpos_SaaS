from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied

class ShopRequiredMixin(LoginRequiredMixin):
    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated and request.shop is None:
            raise PermissionDenied("No shop linked to this account.")
        return super().dispatch(request, *args, **kwargs)