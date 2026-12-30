from pathlib import Path
from zoneinfo import available_timezones

from django import forms
from django.contrib.auth.password_validation import validate_password

from apps.accounts.models import PERMISSION_MODULES, User
from apps.core.forms import TailwindFormMixin
from .models import ShopSettings, SupportTicket

ALL_TIMEZONES = sorted(available_timezones())
ALLOWED_AVATAR_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}


class GeneralSettingsForm(TailwindFormMixin, forms.ModelForm):
    time_zone = forms.ChoiceField(choices=[(tz, tz) for tz in ALL_TIMEZONES])

    class Meta:
        model = ShopSettings
        fields = [
            "language",
            "time_zone",
            "date_format",
            "currency_code",
            "number_format",
            "default_landing_page",
            "theme",
        ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance and getattr(self.instance, "pk", None):
            self.fields["language"].choices = self.instance.get_allowed_language_choices()

    def clean_language(self):
        val = self.cleaned_data.get("language")
        if self.instance and getattr(self.instance, "pk", None):
            allowed = set(self.instance.get_allowed_language_codes())
            if val not in allowed:
                raise forms.ValidationError("This language is not enabled for your account. Contact platform support.")
        return val

    def save(self, commit=True):
        obj = super().save(commit=False)
        symbols = {"INR": "₹", "USD": "$", "EUR": "€", "GBP": "£"}
        obj.currency_symbol = symbols.get(obj.currency_code, "₹")
        if commit:
            obj.save()
        return obj


class AccountProfileForm(TailwindFormMixin, forms.Form):
    business_name = forms.CharField(max_length=150, label="Business / Store name")
    first_name = forms.CharField(max_length=150, required=False, label="First name")
    last_name = forms.CharField(max_length=150, required=False, label="Last name")
    username = forms.CharField(max_length=150, label="Username")
    email = forms.EmailField(label="Account email")
    phone = forms.CharField(max_length=20, required=False, label="Phone number")
    avatar = forms.FileField(required=False, label="Profile photo")
    remove_avatar = forms.BooleanField(required=False, label="Remove current photo")

    def __init__(self, *args, user, shop, **kwargs):
        super().__init__(*args, **kwargs)
        self.user = user
        self.shop = shop

    def clean_username(self):
        username = self.cleaned_data["username"].strip()
        if User.objects.filter(username__iexact=username).exclude(pk=self.user.pk).exists():
            raise forms.ValidationError("This username is already taken.")
        return username

    def clean_avatar(self):
        f = self.cleaned_data.get("avatar")
        if not f:
            return f
        ext = Path(f.name).suffix.lower()
        if ext not in ALLOWED_AVATAR_EXTS:
            raise forms.ValidationError("Upload a valid image (.png, .jpg, .jpeg, .webp, .gif).")
        if f.size > 2 * 1024 * 1024:
            raise forms.ValidationError("Profile photo must be under 2 MB.")
        return f


class NotificationSettingsForm(TailwindFormMixin, forms.ModelForm):
    class Meta:
        model = ShopSettings
        fields = [
            "notify_low_stock",
            "notify_new_order",
            "notify_daily_summary",
            "notify_payment",
            "notify_subscription",
            "notify_email",
            "notify_in_app",
        ]


class IntegrationSettingsForm(TailwindFormMixin, forms.ModelForm):
    wa_cloud_access_token = forms.CharField(
        max_length=300,
        required=False,
        widget=forms.PasswordInput(attrs={"placeholder": "Leave blank to keep existing token", "autocomplete": "new-password"}),
    )

    class Meta:
        model = ShopSettings
        fields = [
            "woo_enabled",
            "woo_store_url",
            "woo_consumer_key",
            "woo_consumer_secret",
            "payment_gateway",
            "payment_gateway_key",
            "whatsapp_enabled",
            "whatsapp_business_phone",
            "wa_delivery_mode",
            "wa_cloud_phone_id",
            "wa_cloud_access_token",
            "email_from_name",
            "email_from_address",
            "webhook_url",
        ]


class StaffUserForm(TailwindFormMixin, forms.Form):
    username = forms.CharField(max_length=150)
    first_name = forms.CharField(max_length=150, required=False)
    last_name = forms.CharField(max_length=150, required=False)
    email = forms.EmailField(required=False)
    phone = forms.CharField(max_length=20, required=False)
    role = forms.ChoiceField(choices=User.Role.choices)
    custom_role_name = forms.CharField(max_length=50, required=False)
    password = forms.CharField(widget=forms.PasswordInput, required=False)
    is_active = forms.BooleanField(required=False, initial=True)

    def __init__(self, *args, shop, instance=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.shop = shop
        self.instance = instance

    def clean_username(self):
        username = self.cleaned_data["username"].strip()
        qs = User.objects.filter(username__iexact=username)
        if self.instance:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise forms.ValidationError("This username is already taken.")
        return username

    def clean_password(self):
        pwd = self.cleaned_data.get("password") or ""
        if not self.instance and not pwd:
            raise forms.ValidationError("Password is required for a new user.")
        if pwd:
            validate_password(pwd)
        return pwd

    def parse_permissions(self, raw_perms: dict) -> dict:
        return {
            module: bool(raw_perms.get(module, False))
            for module, _label in PERMISSION_MODULES
        }


class SupportTicketForm(TailwindFormMixin, forms.ModelForm):
    class Meta:
        model = SupportTicket
        fields = ["kind", "subject", "message"]
        widgets = {"message": forms.Textarea(attrs={"rows": 3})}
