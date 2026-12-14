from django import forms
from django.contrib.auth.forms import AuthenticationForm
from django.contrib.auth.password_validation import validate_password
from django.db import transaction
from apps.core.forms import TailwindFormMixin
from apps.tenants.models import Shop
from .models import User


class LoginForm(TailwindFormMixin, AuthenticationForm):
    pass


class RegisterForm(TailwindFormMixin, forms.Form):
    shop_name = forms.CharField(max_length=150, label="Store name")
    full_name = forms.CharField(max_length=150)
    username = forms.CharField(max_length=150)
    email = forms.EmailField()
    password1 = forms.CharField(widget=forms.PasswordInput, label="Password")
    password2 = forms.CharField(widget=forms.PasswordInput, label="Confirm password")

    def clean_username(self):
        username = self.cleaned_data["username"]
        if User.objects.filter(username__iexact=username).exists():
            raise forms.ValidationError("This username is already taken.")
        return username

    def clean(self):
        data = super().clean()
        p1, p2 = data.get("password1"), data.get("password2")
        if p1 and p2:
            if p1 != p2:
                self.add_error("password2", "Passwords do not match.")
            else:
                try:
                    validate_password(p1)
                except forms.ValidationError as e:
                    self.add_error("password1", e)
        return data

    @transaction.atomic
    def save(self):
        d = self.cleaned_data
        shop = Shop.objects.create(name=d["shop_name"], email=d["email"])
        first, _, last = d["full_name"].strip().partition(" ")
        return User.objects.create_user(
            username=d["username"], email=d["email"], password=d["password1"],
            first_name=first, last_name=last, shop=shop, role=User.Role.OWNER,
        )