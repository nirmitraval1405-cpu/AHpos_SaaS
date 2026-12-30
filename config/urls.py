"""
URL configuration for config project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/6.1/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""
from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.urls import include, path
from apps.core.views import DashboardView, global_search, global_store_switch
from apps.sales import views as sales_views
urlpatterns = [
    path("admin/", admin.site.urls),
    path("platform/", include("apps.platform_admin.urls")),
    path("accounts/", include("apps.accounts.urls")),
    path("", DashboardView.as_view(), name="dashboard"),
    path("search/", global_search, name="global_search"),
    path("switch-store/", global_store_switch, name="global_store_switch"),
    path("products/", include("apps.catalog.urls")),
    path("", include("apps.parties.urls")),
    path("purchases/", include("apps.purchases.urls")),
    path("sales/", include("apps.sales.urls")),
    path("cash/", include("apps.cash.urls")),
    path("reports/", include("apps.reports.urls")),
    path("gst/", include("apps.gst.urls")),
    path("settings/", include("apps.settings_app.urls")),
    path("store-settings/", include("apps.settings_app.store_urls")),
    path("pos/", sales_views.pos, name="pos"),
    path("pos/lookup/", sales_views.pos_lookup, name="pos_lookup"),
]

if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)