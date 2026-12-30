from django.urls import path
from . import views

app_name = "gst"

urlpatterns = [
    path("", views.gst_dashboard, name="overview"),
    path("settings/", views.gst_settings, name="settings"),
    path("registrations/<int:pk>/toggle/", views.gst_registration_toggle, name="registration_toggle"),
    path("validate-gstin/", views.gstin_validate_api, name="validate_gstin"),
    path("rates/", views.gst_rates, name="rates"),
    path("rates/<int:pk>/toggle/", views.gst_rate_toggle, name="rate_toggle"),
    path("hsn/", views.hsn_management, name="hsn"),
    path("hsn/export-products/", views.product_gst_csv_export, name="export_products"),
    path("hsn/import-products/", views.product_gst_csv_import, name="import_products"),
    path("sales-register/", views.gst_sales_register, name="sales_register"),
    path("purchase-register/", views.gst_purchase_register, name="purchase_register"),
    path("itc/", views.itc_management, name="itc"),
    path("itc/<int:pk>/classify/", views.itc_classify_action, name="itc_classify"),
    path("reports/", views.gst_reports_index, name="reports"),
    path("reports/<slug:slug>/", views.gst_report_detail, name="report_detail"),
    path("credit-notes/", views.credit_notes_list, name="credit_notes"),
    path("debit-notes/", views.debit_notes_list, name="debit_notes"),
    path("sales/<int:pk>/return/", views.sales_return_create, name="sales_return_create"),
]
