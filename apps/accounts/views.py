from django import forms
from django.contrib.auth import login
from django.contrib.auth.views import LoginView
from django.shortcuts import redirect, render
from django.urls import reverse, reverse_lazy
from django.views.generic import FormView

from apps.core.forms import TailwindFormMixin
from apps.settings_app.models import ShopSettings
from apps.settings_app.services import record_login_event, track_session
from apps.settings_app.totp import verify_totp
from .forms import LoginForm, RegisterForm
from .models import User


class TwoFactorForm(TailwindFormMixin, forms.Form):
    code = forms.CharField(max_length=6, label="6-digit authenticator code")


class ShopLoginView(LoginView):
    template_name = "accounts/auth_form.html"
    authentication_form = LoginForm
    redirect_authenticated_user = True
    extra_context = {
        "title": "Welcome back",
        "subtitle": "Sign in to manage your store.",
        "button": "Sign in",
        "alt_text": "New store?",
        "alt_link": "Create account",
        "alt_url": "accounts:register",
    }

    def get_success_url(self):
        explicit = self.get_redirect_url()
        if explicit:
            return explicit
        if self.request.user.is_platform_admin() and getattr(self.request.user, "shop_id", None) is None:
            return reverse("platform:overview")
        shop = getattr(self.request.user, "shop", None)
        if shop is not None:
            landing = ShopSettings.for_shop(shop).default_landing_page
            try:
                return reverse(landing)
            except Exception:
                pass
        return super().get_success_url()

    def form_valid(self, form):
        user = form.get_user()
        if user.shop_id and (not user.shop.is_active or user.shop.suspended_at is not None):
            form.add_error(None, f"This business account is suspended. {user.shop.suspension_reason or ''}".strip())
            record_login_event(self.request, user=user, status="failed", note="Blocked login for suspended tenant")
            return self.form_invalid(form)
        if user.two_factor_enabled and user.totp_secret:
            self.request.session["pending_2fa_user_id"] = user.pk
            next_url = self.get_redirect_url()
            if next_url:
                self.request.session["pending_2fa_next"] = next_url
            return redirect("accounts:verify_2fa")

        login(self.request, user)
        record_login_event(self.request, user=user, status="success")
        track_session(self.request, user)
        return redirect(self.get_success_url())

    def form_invalid(self, form):
        record_login_event(
            self.request,
            username=self.request.POST.get("username", ""),
            status="failed",
            note="Invalid username or password",
        )
        return super().form_invalid(form)


def verify_2fa(request):
    uid = request.session.get("pending_2fa_user_id")
    if not uid:
        return redirect("accounts:login")
    user = User.objects.filter(pk=uid, is_active=True).first()
    if not user:
        return redirect("accounts:login")

    form = TwoFactorForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        code = form.cleaned_data["code"]
        if verify_totp(user.totp_secret, code):
            request.session.pop("pending_2fa_user_id", None)
            next_url = request.session.pop("pending_2fa_next", None)
            login(request, user)
            record_login_event(request, user=user, status="success", note="2FA verified")
            track_session(request, user)
            if next_url:
                return redirect(next_url)
            if user.is_platform_admin() and getattr(user, "shop_id", None) is None:
                return redirect("platform:overview")
            if user.shop:
                return redirect(ShopSettings.for_shop(user.shop).default_landing_page)
            return redirect("dashboard")
        record_login_event(request, user=user, status="2fa_failed", note="Invalid 2FA code")
        form.add_error("code", "Invalid 6-digit code. Please try again.")

    return render(
        request,
        "accounts/auth_form.html",
        {
            "form": form,
            "title": "Two-factor verification",
            "subtitle": f"Enter the 6-digit code for {user.username}.",
            "button": "Verify & Sign in",
            "alt_text": "Wrong account?",
            "alt_link": "Back to sign in",
            "alt_url": "accounts:login",
        },
    )


class RegisterView(FormView):
    template_name = "accounts/auth_form.html"
    form_class = RegisterForm
    success_url = reverse_lazy("dashboard")
    extra_context = {
        "title": "Create your store",
        "subtitle": "Start billing in minutes.",
        "button": "Create account",
        "alt_text": "Already have an account?",
        "alt_link": "Sign in",
        "alt_url": "accounts:login",
    }

    def form_valid(self, form):
        user = form.save()
        login(self.request, user)
        record_login_event(self.request, user=user, status="success", note="Account registered")
        track_session(self.request, user)
        return super().form_valid(form)
