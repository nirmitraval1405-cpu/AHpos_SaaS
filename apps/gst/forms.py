from django import forms
from django.utils import timezone

from apps.core.forms import TailwindFormMixin
from .indian_states import STATE_CHOICES, validate_gstin
from .models import CreditNote, DebitNote, GSTRegistration, GSTTaxRate, HSNCode, SalesReturn


class GSTRegistrationForm(TailwindFormMixin, forms.ModelForm):
    state_code = forms.ChoiceField(choices=STATE_CHOICES, required=False, label="State & Code")
    default_place_of_supply = forms.ChoiceField(choices=STATE_CHOICES, required=False, label="Default Place of Supply")

    class Meta:
        model = GSTRegistration
        fields = [
            "legal_name",
            "trade_name",
            "registration_type",
            "gstin",
            "pan",
            "state_code",
            "registered_address",
            "registration_date",
            "default_place_of_supply",
            "is_default",
            "is_active",
        ]
        widgets = {
            "registered_address": forms.Textarea(attrs={"rows": 2}),
            "registration_date": forms.DateInput(attrs={"type": "date"}),
        }

    def clean_gstin(self):
        raw = (self.cleaned_data.get("gstin") or "").strip().upper()
        reg_type = self.cleaned_data.get("registration_type")
        if reg_type == GSTRegistration.RegistrationType.UNREGISTERED:
            return raw
        if not raw:
            raise forms.ValidationError("GSTIN is required for Regular or Composition registration.")
        ok, info = validate_gstin(raw)
        if not ok:
            raise forms.ValidationError(info["error"])
        return info["gstin"]

    def save(self, commit=True):
        inst = super().save(commit=False)
        if inst.gstin:
            ok, info = validate_gstin(inst.gstin)
            if ok:
                inst.state_code = inst.state_code or info["state_code"]
                inst.state_name = info["state_name"]
                inst.pan = inst.pan or info["pan"]
        if commit:
            inst.save()
        return inst


class GSTTaxRateForm(TailwindFormMixin, forms.ModelForm):
    class Meta:
        model = GSTTaxRate
        fields = [
            "name",
            "tax_category",
            "cgst_rate",
            "sgst_rate",
            "igst_rate",
            "utgst_applicable",
            "utgst_rate",
            "cess_rate",
            "effective_from",
            "effective_to",
            "is_active",
        ]
        widgets = {
            "effective_from": forms.DateInput(attrs={"type": "date"}),
            "effective_to": forms.DateInput(attrs={"type": "date"}),
        }


class HSNCodeForm(TailwindFormMixin, forms.ModelForm):
    class Meta:
        model = HSNCode
        fields = ["code", "kind", "description", "tax_category", "default_gst_rate", "cess_rate", "is_active"]

    def clean_code(self):
        code = (self.cleaned_data.get("code") or "").strip().upper()
        if not code:
            raise forms.ValidationError("HSN/SAC code is required.")
        return code


class SalesReturnHeaderForm(TailwindFormMixin, forms.Form):
    return_date = forms.DateField(initial=timezone.localdate, widget=forms.DateInput(attrs={"type": "date"}))
    refund_mode = forms.ChoiceField(choices=SalesReturn.RefundMode.choices)
    reason = forms.CharField(max_length=200)


class ManualNoteForm(TailwindFormMixin, forms.Form):
    party_name = forms.CharField(max_length=150)
    party_gstin = forms.CharField(max_length=15, required=False)
    place_of_supply_code = forms.ChoiceField(choices=STATE_CHOICES, required=False)
    issue_date = forms.DateField(initial=timezone.localdate, widget=forms.DateInput(attrs={"type": "date"}))
    taxable_amount = forms.DecimalField(max_digits=12, decimal_places=2, min_value=0)
    gst_rate = forms.DecimalField(max_digits=5, decimal_places=2, min_value=0, initial=18)
    cess_amount = forms.DecimalField(max_digits=12, decimal_places=2, min_value=0, initial=0)
    reason = forms.CharField(max_length=255)
