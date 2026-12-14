from django.contrib.auth import login
from django.contrib.auth.views import LoginView
from django.urls import reverse_lazy
from django.views.generic import FormView
from .forms import LoginForm, RegisterForm


class ShopLoginView(LoginView):
    template_name = "accounts/auth_form.html"
    authentication_form = LoginForm
    redirect_authenticated_user = True
    extra_context = {
        "title": "Welcome back", "subtitle": "Sign in to manage your store.",
        "button": "Sign in", "alt_text": "New store?",
        "alt_link": "Create account", "alt_url": "accounts:register",
    }


class RegisterView(FormView):
    template_name = "accounts/auth_form.html"
    form_class = RegisterForm
    success_url = reverse_lazy("dashboard")
    extra_context = {
        "title": "Create your store", "subtitle": "Start billing in minutes.",
        "button": "Create account", "alt_text": "Already have an account?",
        "alt_link": "Sign in", "alt_url": "accounts:login",
    }

    def form_valid(self, form):
        login(self.request, form.save())
        return super().form_valid(form)