from decimal import Decimal

from django import forms
from django.forms import inlineformset_factory
from django.utils import timezone

from apps.catalog.models import Product
from apps.parties.models import Supplier, SupplierLedger
from apps.tenants.models import Store
from .models import Purchase, PurchaseItem, PurchasePayment, PurchaseReturn, ZERO

INPUT_CLS = "w-full rounded-xl border border-slate-200 bg-white px-3 py-2 text-sm text-slate-800 focus:border-brand-500 focus:outline-none"
SELECT_CLS = INPUT_CLS
TEXTAREA_CLS = INPUT_CLS


class PurchaseForm(forms.ModelForm):
    edit_reason = forms.CharField(
        required=False,
        widget=forms.TextInput(
            attrs={"class": INPUT_CLS, "placeholder": "Required when editing a posted bill (e.g. Supplier revised rate)"}
        ),
        label="Modification reason",
    )

    class Meta:
        model = Purchase
        fields = [
            "supplier",
            "bill_no",
            "date",
            "due_date",
            "status",
            "discount",
            "additional_charges",
            "notes",
        ]
        widgets = {
            "supplier": forms.Select(attrs={"class": SELECT_CLS}),
            "bill_no": forms.TextInput(attrs={"class": INPUT_CLS, "placeholder": "Auto-generated if blank (e.g. PB-00001)"}),
            "date": forms.DateInput(attrs={"class": INPUT_CLS, "type": "date"}),
            "due_date": forms.DateInput(attrs={"class": INPUT_CLS, "type": "date"}),
            "status": forms.Select(attrs={"class": SELECT_CLS}),
            "discount": forms.NumberInput(attrs={"class": INPUT_CLS, "step": "0.01", "min": "0"}),
            "additional_charges": forms.NumberInput(attrs={"class": INPUT_CLS, "step": "0.01", "min": "0"}),
            "notes": forms.Textarea(attrs={"class": TEXTAREA_CLS, "rows": 2, "placeholder": "Optional supplier invoice notes"}),
        }

    def __init__(self, *args, shop=None, store=None, is_posted_edit=False, **kwargs):
        super().__init__(*args, **kwargs)
        for opt in ("discount", "additional_charges", "date"):
            if opt in self.fields:
                self.fields[opt].required = False
        if shop is not None:
            sq = Store.scoped_q(store)
            self.fields["supplier"].queryset = Supplier.objects.filter(sq, shop=shop, is_active=True).order_by("name")
        if is_posted_edit:
            self.fields["status"].choices = [(Purchase.Status.POSTED, "Posted")]
            self.fields["edit_reason"].required = True

    def clean_discount(self):
        return self.cleaned_data.get("discount") or ZERO

    def clean_additional_charges(self):
        return self.cleaned_data.get("additional_charges") or ZERO

    def clean_date(self):
        return self.cleaned_data.get("date") or timezone.localdate()


class ItemForm(forms.ModelForm):
    class Meta:
        model = PurchaseItem
        fields = ["product", "qty", "cost_price", "discount", "gst_rate"]
        widgets = {
            "product": forms.Select(attrs={"class": SELECT_CLS}),
            "qty": forms.NumberInput(attrs={"class": INPUT_CLS, "step": "0.01", "min": "0.01"}),
            "cost_price": forms.NumberInput(attrs={"class": INPUT_CLS, "step": "0.01", "min": "0"}),
            "discount": forms.NumberInput(attrs={"class": INPUT_CLS, "step": "0.01", "min": "0"}),
            "gst_rate": forms.NumberInput(attrs={"class": INPUT_CLS, "step": "0.01", "min": "0", "max": "100"}),
        }

    def __init__(self, *args, shop=None, store=None, **kwargs):
        super().__init__(*args, **kwargs)
        for opt in ("discount", "gst_rate"):
            if opt in self.fields:
                self.fields[opt].required = False
        if shop is not None:
            self.fields["product"].queryset = (
                Product.objects.filter(shop=shop, is_deleted=False).for_store(store).order_by("name")
            )

    def clean_discount(self):
        return self.cleaned_data.get("discount") or ZERO

    def clean_gst_rate(self):
        return self.cleaned_data.get("gst_rate") or ZERO


ItemFormSet = inlineformset_factory(Purchase, PurchaseItem, form=ItemForm, extra=1, can_delete=True)


class SupplierPaymentForm(forms.Form):
    supplier = forms.ModelChoiceField(
        queryset=Supplier.objects.none(),
        widget=forms.Select(attrs={"class": SELECT_CLS}),
    )
    purchase = forms.ModelChoiceField(
        queryset=Purchase.objects.none(),
        required=False,
        empty_label="Auto-allocate across open bills (FIFO)",
        widget=forms.Select(attrs={"class": SELECT_CLS}),
    )
    amount = forms.DecimalField(
        max_digits=12,
        decimal_places=2,
        min_value=Decimal("0.00"),
        initial=Decimal("0.00"),
        widget=forms.NumberInput(attrs={"class": INPUT_CLS, "step": "0.01", "min": "0"}),
        label="Payment amount (₹)",
    )
    apply_credit = forms.DecimalField(
        max_digits=12,
        decimal_places=2,
        min_value=Decimal("0.00"),
        initial=Decimal("0.00"),
        required=False,
        widget=forms.NumberInput(attrs={"class": INPUT_CLS, "step": "0.01", "min": "0"}),
        label="Apply supplier credit (₹)",
    )
    payment_mode = forms.ChoiceField(
        choices=PurchasePayment.Mode.choices,
        widget=forms.Select(attrs={"class": SELECT_CLS}),
    )
    payment_date = forms.DateField(
        initial=timezone.localdate,
        widget=forms.DateInput(attrs={"class": INPUT_CLS, "type": "date"}),
    )
    reference_no = forms.CharField(
        required=False,
        max_length=80,
        widget=forms.TextInput(attrs={"class": INPUT_CLS, "placeholder": "UTR / Cheque No. / Transaction Ref"}),
    )
    notes = forms.CharField(
        required=False,
        widget=forms.TextInput(attrs={"class": INPUT_CLS, "placeholder": "Payment notes"}),
    )
    idempotency_key = forms.CharField(required=False, widget=forms.HiddenInput())

    def __init__(self, *args, shop=None, store=None, fixed_purchase=None, **kwargs):
        super().__init__(*args, **kwargs)
        if shop is not None:
            sq = Store.scoped_q(store)
            self.fields["supplier"].queryset = Supplier.objects.filter(sq, shop=shop).order_by("name")
            bills_qs = Purchase.objects.filter(
                sq, shop=shop, status=Purchase.Status.POSTED
            ).select_related("supplier").order_by("-date", "-id")
            if fixed_purchase is not None:
                bills_qs = bills_qs.filter(pk=fixed_purchase.pk)
                self.fields["supplier"].initial = fixed_purchase.supplier_id
                self.fields["purchase"].initial = fixed_purchase.pk
                self.fields["amount"].initial = fixed_purchase.outstanding_amount
            self.fields["purchase"].queryset = bills_qs


class SupplierAdjustmentForm(forms.Form):
    adj_type = forms.ChoiceField(
        choices=[
            (SupplierLedger.EntryType.DEBIT_ADJ, "Debit Adjustment (Reduces Payable)"),
            (SupplierLedger.EntryType.CREDIT_ADJ, "Credit Adjustment (Increases Payable)"),
        ],
        widget=forms.Select(attrs={"class": SELECT_CLS}),
        label="Adjustment Type",
    )
    amount = forms.DecimalField(
        max_digits=12,
        decimal_places=2,
        min_value=Decimal("0.01"),
        widget=forms.NumberInput(attrs={"class": INPUT_CLS, "step": "0.01", "min": "0.01"}),
    )
    reference_no = forms.CharField(
        required=False,
        max_length=48,
        widget=forms.TextInput(attrs={"class": INPUT_CLS, "placeholder": "Optional reference #"}),
    )
    note = forms.CharField(
        widget=forms.TextInput(attrs={"class": INPUT_CLS, "placeholder": "Reason for adjustment (required)"}),
    )


class PurchaseReturnHeaderForm(forms.Form):
    reason = forms.ChoiceField(
        choices=PurchaseReturn.Reason.choices,
        widget=forms.Select(attrs={"class": SELECT_CLS}),
    )
    return_date = forms.DateField(
        initial=timezone.localdate,
        widget=forms.DateInput(attrs={"class": INPUT_CLS, "type": "date"}),
    )
    notes = forms.CharField(
        required=False,
        widget=forms.Textarea(attrs={"class": TEXTAREA_CLS, "rows": 2, "placeholder": "Condition / inspection notes"}),
    )
