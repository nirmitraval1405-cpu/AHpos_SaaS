from django.urls import path
from . import views

urlpatterns = [
    # Purchases & Bills
    path("purchases/", views.purchase_list, name="purchases"),
    path("purchases/add/", views.purchase_add, name="purchase_add"),
    path("purchases/<int:pk>/", views.purchase_detail, name="purchase_detail"),
    path("purchases/<int:pk>/edit/", views.purchase_edit, name="purchase_edit"),
    path("purchases/<int:pk>/lock/", views.purchase_toggle_lock, name="purchase_toggle_lock"),
    path("purchases/<int:pk>/pay/", views.supplier_payment_create, name="purchase_pay"),
    path("purchases/<int:pk>/return/", views.purchase_return_create, name="purchase_return_create"),
    # Supplier Payables
    path("payables/", views.payables_dashboard, name="payables_dashboard"),
    path("payables/bills/", views.supplier_bills, name="supplier_bills"),
    path("payables/pay/", views.supplier_payment_create, name="supplier_payment_create"),
    path("payables/payments/", views.payment_history, name="supplier_payment_history"),
    # Supplier Ledger
    path("suppliers/<int:pk>/ledger/", views.supplier_ledger, name="supplier_ledger"),
    path("suppliers/<int:pk>/ledger/export/", views.supplier_ledger_export, name="supplier_ledger_export"),
    path("suppliers/<int:pk>/adjust/", views.supplier_ledger_adjust, name="supplier_ledger_adjust"),
    # Purchase Returns
    path("purchases/returns/", views.purchase_returns_list, name="purchase_returns_list"),
    path("purchases/returns/new/", views.purchase_return_select, name="purchase_return_select"),
    path("purchases/returns/<int:pk>/", views.purchase_return_detail, name="purchase_return_detail"),
    path("purchases/returns/<int:pk>/approve/", views.purchase_return_approve, name="purchase_return_approve"),
]
