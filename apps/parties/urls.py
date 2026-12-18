from django.urls import path
from . import views

urlpatterns = [
    path("customers/due/", views.customers_due, name="customers_due"),
    path("customers/<int:pk>/statement/", views.customer_statement, name="customers_statement"),
    path("customers/<int:pk>/collect/", views.customer_collect_due, name="customers_collect_due"),
    path("customers/<int:pk>/loyalty/", views.customer_adjust_loyalty, name="customers_adjust_loyalty"),
]
for kind in ("customers", "suppliers"):
    urlpatterns += [
        path(f"{kind}/", views.party_list, {"kind": kind}, name=kind),
        path(f"{kind}/add/", views.party_edit, {"kind": kind}, name=f"{kind}_add"),
        path(f"{kind}/<int:pk>/", views.party_edit, {"kind": kind}, name=f"{kind}_edit"),
        path(f"{kind}/code/generate/", views.party_code_generate, {"kind": kind}, name=f"{kind}_code_generate"),
    ]