from django import forms

from apps.core.forms import TailwindFormMixin

PARTY_FIELDS = [
    "name",
    "code",
    "phone",
    "email",
    "tax_number",
    "address",
    "shipping_address",
    "city",
    "country",
    "notes",
    "is_active",
]
TEXTAREA_FIELDS = ("address", "shipping_address", "notes")


def build_party_form(model):
    """Build a ModelForm for Customer or Supplier with shop-scoped validation."""
    from .models import Customer, Supplier

    form_fields = list(PARTY_FIELDS)
    if model is Customer:
        form_fields.insert(form_fields.index("notes"), "credit_limit")
    elif model is Supplier:
        form_fields.insert(form_fields.index("notes"), "opening_balance")

    class _PartyForm(TailwindFormMixin, forms.ModelForm):
        class Meta:
            fields = form_fields
            widgets = {name: forms.Textarea(attrs={"rows": 2}) for name in TEXTAREA_FIELDS}

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.fields["code"].help_text = (
                f"Leave blank to auto-generate ({model.code_prefix}-00001)."
            )

        def clean_code(self):
            code = self.cleaned_data["code"].strip()
            if code:
                qs = model.objects.filter(shop=self.instance.shop, code__iexact=code)
                if qs.exclude(pk=self.instance.pk).exists():
                    raise forms.ValidationError("This code is already in use.")
            return code

        def clean_credit_limit(self):
            val = self.cleaned_data.get("credit_limit")
            if val is not None and val < 0:
                raise forms.ValidationError("Credit limit cannot be negative.")
            return val

        def clean_opening_balance(self):
            val = self.cleaned_data.get("opening_balance")
            if val is not None and val < 0:
                raise forms.ValidationError("Opening balance cannot be negative.")
            return val

    _PartyForm.Meta.model = model
    return forms.modelform_factory(
        model,
        form=_PartyForm,
        fields=form_fields,
        widgets={name: forms.Textarea(attrs={"rows": 2}) for name in TEXTAREA_FIELDS},
    )
