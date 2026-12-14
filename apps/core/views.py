from django.views.generic import TemplateView
from .mixins import ShopRequiredMixin

class DashboardView(ShopRequiredMixin, TemplateView):
    template_name = "core/dashboard.html"