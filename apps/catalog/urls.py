from django.urls import path
from . import label_views, transfer_views, views

urlpatterns = [
    path("", views.product_list, name="products"),
    path("batch/", views.product_batch_action, name="product_batch_action"),
    path("add/", views.product_edit, name="product_add"),
    path("<int:pk>/edit/", views.product_edit, name="product_edit"),
    path("<int:pk>/stock/", views.stock_adjust, name="stock_adjust"),
    path("<int:pk>/barcode/", views.product_barcode, name="product_barcode"),
    path("barcode/generate/", views.barcode_generate, name="barcode_generate"),
    path("labels/", label_views.barcode_labels, name="barcode_labels"),
    path("labels/svg/", label_views.label_barcode_svg, name="label_barcode_svg"),
    path("labels/generate/", label_views.label_generate_barcodes, name="label_generate_barcodes"),
    path("labels/update-barcode/", label_views.label_update_barcode, name="label_update_barcode"),
    path("labels/templates/", label_views.label_save_template, name="label_save_template"),
    path("labels/pdf/", label_views.label_export_pdf, name="label_export_pdf"),
    path("transfers/", transfer_views.transfer_list, name="transfer_list"),
    path("transfers/add/", transfer_views.transfer_create, name="transfer_create"),
    path("transfers/branch-stock/", transfer_views.transfer_store_stock, name="transfer_store_stock"),
    path("transfers/<int:pk>/", transfer_views.transfer_detail, name="transfer_detail"),
    path("transfers/<int:pk>/dispatch/", transfer_views.transfer_dispatch, name="transfer_dispatch"),
    path("transfers/<int:pk>/receive/", transfer_views.transfer_receive, name="transfer_receive"),
    path("transfers/<int:pk>/cancel/", transfer_views.transfer_cancel, name="transfer_cancel"),
    path("category/add/", views.category_add, name="category_add"),
    path("brands/", views.brand_list, name="brands"),
    path("brands/<int:pk>/delete/", views.brand_delete, name="brand_delete"),
]