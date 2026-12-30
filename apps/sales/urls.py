from django.urls import path
from . import views

urlpatterns = [
    path("", views.sale_list, name="sales"),
    path("checkout/", views.checkout, name="checkout"),
    path("<int:pk>/", views.sale_detail, name="sale_detail"),
    path("<int:pk>/pdf/", views.sale_invoice_pdf, name="sale_invoice_pdf"),
    path("<int:pk>/note/", views.sale_note, name="sale_note"),
    path("<int:pk>/email/", views.sale_email, name="sale_email"),
    path("<int:pk>/whatsapp/", views.sale_whatsapp_send, name="sale_whatsapp_send"),
    path("<int:pk>/void/", views.sale_void, name="sale_void"),
]