from pathlib import Path
from zoneinfo import available_timezones

from django import forms

from apps.core.forms import TailwindFormMixin
from apps.tenants.models import Store
from .models import StoreSettings

ALL_TIMEZONES = sorted(available_timezones())
ALLOWED_LOGO_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg"}
DAY_CHOICES = [("Mon", "Mon"), ("Tue", "Tue"), ("Wed", "Wed"), ("Thu", "Thu"), ("Fri", "Fri"), ("Sat", "Sat"), ("Sun", "Sun")]


class StoreInfoForm(TailwindFormMixin, forms.ModelForm):
    remove_logo = forms.BooleanField(required=False, label="Remove current logo")

    class Meta:
        model = Store
        fields = [
            "name", "code", "description", "email", "phone", "alt_phone",
            "address", "city", "state", "country", "pin_code", "gst_no",
            "business_type", "registration_no", "website", "opening_date", "logo",
        ]
        widgets = {
            "description": forms.Textarea(attrs={"rows": 2}),
            "address": forms.Textarea(attrs={"rows": 2}),
            "opening_date": forms.DateInput(attrs={"type": "date"}),
        }

    def clean_code(self):
        code = (self.cleaned_data.get("code") or "").strip().upper()
        if code:
            qs = Store.objects.filter(shop=self.instance.shop, code__iexact=code).exclude(pk=self.instance.pk)
            if qs.exists():
                raise forms.ValidationError("Another store in your business already uses this code.")
        return code

    def clean_logo(self):
        f = self.cleaned_data.get("logo")
        if not f or not hasattr(f, "size"):
            return f
        ext = Path(f.name).suffix.lower()
        if ext not in ALLOWED_LOGO_EXTS:
            raise forms.ValidationError("Upload a valid image (.png, .jpg, .jpeg, .webp, .gif, .svg).")
        if f.size > 2 * 1024 * 1024:
            raise forms.ValidationError("Store logo must be under 2 MB.")
        return f


class TaxGstForm(TailwindFormMixin, forms.ModelForm):
    class Meta:
        model = StoreSettings
        fields = [
            "gst_enabled", "gst_registration_type", "legal_name", "trade_name",
            "pan_number", "state_code", "gst_registration_date", "default_place_of_supply",
            "tax_calc_mode", "tax_scope", "default_gst_rate", "cgst_rate", "sgst_rate",
            "igst_rate", "utgst_rate", "composition_rate", "default_gst_invoice_format",
            "enable_reverse_charge", "hsn_required", "product_level_tax",
        ]
        widgets = {
            "gst_registration_date": forms.DateInput(attrs={"type": "date"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for opt in ("composition_rate", "default_gst_invoice_format"):
            if opt in self.fields:
                self.fields[opt].required = False

    def clean_composition_rate(self):
        val = self.cleaned_data.get("composition_rate")
        if val in (None, ""):
            return self.instance.composition_rate if self.instance and self.instance.pk else 1
        return val

    def clean_default_gst_invoice_format(self):
        return self.cleaned_data.get("default_gst_invoice_format") or (
            self.instance.default_gst_invoice_format if self.instance and self.instance.pk else "a4"
        )


class InvoiceSettingsForm(TailwindFormMixin, forms.ModelForm):
    class Meta:
        model = StoreSettings
        fields = [
            "invoice_prefix", "invoice_format", "auto_invoice_numbering", "invoice_starting_no",
            "invoice_header", "invoice_footer", "invoice_terms",
            "inv_show_logo", "inv_show_gstin", "inv_show_customer", "inv_show_hsn",
            "inv_show_tax_breakdown", "inv_show_discount", "inv_show_payment",
        ]
        widgets = {"invoice_terms": forms.Textarea(attrs={"rows": 2})}

    def __init__(self, *args, invoices_exist=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.invoices_exist = invoices_exist
        if invoices_exist:
            self.fields["invoice_starting_no"].disabled = True
            self.fields["invoice_starting_no"].help_text = "Locked after your first invoice to preserve invoice history."


class ReceiptSettingsForm(TailwindFormMixin, forms.ModelForm):
    class Meta:
        model = StoreSettings
        fields = [
            "receipt_width", "rcpt_show_logo", "rcpt_show_name", "rcpt_show_address",
            "rcpt_show_phone", "rcpt_show_gstin", "receipt_header", "receipt_footer",
            "receipt_thank_you", "rcpt_show_barcode", "rcpt_show_qr", "rcpt_show_cashier",
            "rcpt_show_customer", "rcpt_show_sku", "rcpt_show_discount", "rcpt_show_tax",
            "rcpt_show_payment", "rcpt_show_change", "default_printer",
        ]


class PaymentSettingsForm(TailwindFormMixin, forms.ModelForm):
    class Meta:
        model = StoreSettings
        fields = [
            "pay_cash", "pay_upi", "pay_card", "pay_cheque", "pay_bank_transfer",
            "pay_wallet", "pay_credit", "pay_other", "default_payment_method",
            "allow_split_payments", "allow_partial_payments", "enable_customer_credit",
            "payment_instructions",
        ]
        widgets = {"payment_instructions": forms.Textarea(attrs={"rows": 2})}

    def clean(self):
        data = super().clean()
        if not any(
            data.get(f)
            for f in ("pay_cash", "pay_upi", "pay_card", "pay_cheque", "pay_bank_transfer", "pay_wallet", "pay_credit", "pay_other")
        ):
            raise forms.ValidationError("At least one payment method must remain enabled.")
        return data


class InventorySettingsForm(TailwindFormMixin, forms.ModelForm):
    class Meta:
        model = StoreSettings
        fields = [
            "stock_management_enabled", "allow_negative_stock", "low_stock_threshold",
            "default_stock_unit", "enable_expiry_tracking", "enable_batch_tracking",
            "enable_serial_tracking", "enable_barcode_scanning", "default_barcode_type",
            "default_label_size", "enable_stock_alerts", "enable_stock_adjustments",
            "require_adjustment_approval", "stock_valuation_method",
        ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["default_label_size"].required = False

    def clean_default_label_size(self):
        return self.cleaned_data.get("default_label_size") or (self.instance.default_label_size if self.instance else "50x25") or "50x25"


class ProductSettingsForm(TailwindFormMixin, forms.ModelForm):
    class Meta:
        model = StoreSettings
        fields = [
            "default_product_type", "enable_variants", "enable_size_color_variants",
            "enable_sku", "enable_barcode", "enable_product_images", "enable_multi_images",
            "enable_categories", "enable_brands", "enable_units",
            "enable_product_discounts", "enable_product_gst", "enable_wholesale_pricing",
        ]


class CustomerSettingsForm(TailwindFormMixin, forms.ModelForm):
    class Meta:
        model = StoreSettings
        fields = [
            "enable_customer_management", "enable_guest_checkout", "require_customer_name",
            "require_customer_phone", "enable_customer_gstin", "enable_customer_credit_limit",
            "enable_loyalty_points", "loyalty_earn_per_100", "loyalty_point_value",
            "enable_customer_history", "enable_customer_groups",
        ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["loyalty_earn_per_100"].required = False
        self.fields["loyalty_point_value"].required = False

    def clean_loyalty_earn_per_100(self):
        val = self.cleaned_data.get("loyalty_earn_per_100")
        return val if val is not None else (self.instance.loyalty_earn_per_100 if self.instance else 1)

    def clean_loyalty_point_value(self):
        val = self.cleaned_data.get("loyalty_point_value")
        return val if val is not None else (self.instance.loyalty_point_value if self.instance else 1)


class SalesSettingsForm(TailwindFormMixin, forms.ModelForm):
    class Meta:
        model = StoreSettings
        fields = [
            "enable_discounts", "allow_custom_discounts", "max_discount_pct",
            "require_discount_approval", "allow_sale_cancellation", "require_cancel_reason",
            "enable_sales_returns", "enable_exchanges", "enable_quotations",
            "enable_hold_resume", "enable_cashier_tracking", "enable_customer_selection",
            "auto_print_receipt", "enable_cash_drawer",
        ]


class CashManagementForm(TailwindFormMixin, forms.ModelForm):
    class Meta:
        model = StoreSettings
        fields = [
            "enable_opening_cash", "require_opening_cash", "enable_cash_in",
            "enable_cash_out", "require_cash_out_reason", "enable_closing_reconciliation",
            "enable_cash_difference", "require_eod_closing", "enable_cashier_cash_reports",
            "allow_multiple_open_shifts",
        ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["allow_multiple_open_shifts"].required = False


class StoreTimingsForm(TailwindFormMixin, forms.ModelForm):
    store_timezone = forms.ChoiceField(choices=[(tz, tz) for tz in ALL_TIMEZONES])
    working_days = forms.MultipleChoiceField(choices=DAY_CHOICES, required=False, widget=forms.CheckboxSelectMultiple)
    weekly_holidays = forms.MultipleChoiceField(choices=DAY_CHOICES, required=False, widget=forms.CheckboxSelectMultiple)

    class Meta:
        model = StoreSettings
        fields = ["opening_time", "closing_time", "working_days", "weekly_holidays", "special_holidays", "store_timezone"]
        widgets = {
            "opening_time": forms.TimeInput(attrs={"type": "time"}),
            "closing_time": forms.TimeInput(attrs={"type": "time"}),
            "special_holidays": forms.Textarea(attrs={"rows": 2, "placeholder": "e.g. 2026-11-01 Diwali, 2026-08-15 Independence Day"}),
        }


class StoreCustomizationForm(TailwindFormMixin, forms.ModelForm):
    class Meta:
        model = StoreSettings
        fields = [
            "display_name", "pos_theme", "primary_color", "secondary_color",
            "dashboard_show_chart", "dashboard_show_top_products",
            "default_pos_layout", "default_product_view",
        ]
        widgets = {
            "display_name": forms.TextInput(attrs={"placeholder": "Leave blank to use store name"}),
            "primary_color": forms.TextInput(attrs={"type": "color", "class": "h-11 w-24 cursor-pointer rounded-xl border border-slate-200 bg-white p-1"}),
            "secondary_color": forms.TextInput(attrs={"type": "color", "class": "h-11 w-24 cursor-pointer rounded-xl border border-slate-200 bg-white p-1"}),
        }
