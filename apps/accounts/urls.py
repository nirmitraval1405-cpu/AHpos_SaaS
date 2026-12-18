from django.contrib.auth.views import LogoutView
from django.urls import path
from . import views

app_name = "accounts"
urlpatterns = [
    path("login/", views.ShopLoginView.as_view(), name="login"),
    path("2fa/", views.verify_2fa, name="verify_2fa"),
    path("register/", views.RegisterView.as_view(), name="register"),
    path("logout/", LogoutView.as_view(), name="logout"),
]