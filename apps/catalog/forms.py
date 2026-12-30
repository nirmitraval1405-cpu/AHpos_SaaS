from pathlib import Path
from django import forms

from apps.core.forms import TailwindFormMixin
from apps.parties.models import Supplier
from .models import Brand, Category, Product

ALLOWED_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}


class CategoryForm(TailwindFormMixin, forms.ModelForm):
    class Meta:
        model = Category
        fields = ["name", "parent", "description", "is_hidden"]

    def __init__(self, *args, shop=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.shop = shop
        self.fields["parent"].required = False
        self.fields["description"].required = False
        self.fields["is_hidden"].required = False
        if shop is not None:
            qs = Category.objects.filter(shop=shop)
            if self.instance and self.instance.pk:
                qs = qs.exclude(pk__in=self.instance.descendant_ids())
            self.fields["parent"].queryset = qs
        else:
            self.fields["parent"].queryset = Category.objects.none()

    def clean_name(self):
        name = (self.cleaned_data.get("name") or "").strip()
        if not name:
            raise forms.ValidationError("Category name is required.")
        return name


class BrandForm(TailwindFormMixin, forms.ModelForm):
    class Meta:
        model = Brand
        fields = ["name"]

    def __init__(self, *args, shop=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.shop = shop
        self.fields["name"].widget.attrs["placeholder"] = "Enter brand name"

    def clean_name(self):
        name = (self.cleaned_data.get("name") or "").strip()
        if not name:
            raise forms.ValidationError("Brand name is required.")
        if self.shop and Brand.objects.filter(shop=self.shop, name__iexact=name).exclude(pk=self.instance.pk).exists():
            raise forms.ValidationError("This brand already exists.")
        return name


class ProductForm(TailwindFormMixin, forms.ModelForm):
    PRICING_FIELDS = (
        "mrp", "sell_price", "cost_price", "discount_pct", "tax_category", "gst_rate", "cess_rate",
        "hsn_code", "unit", "tax_inclusive", "is_exempt", "tax_effective_from",
        "gst_tax_rate", "woo_tax_class",
    )

    opening_stock = forms.DecimalField(min_value=0, initial=0, required=False)

    class Meta:
        model = Product
        fields = [
            "name", "sku", "barcode", "category", "supplier", "product_type", "brand", "product_group",
            "variant", "colour", "size", "weight", "image", "reorder_level", "is_active",
            "mrp", "sell_price", "cost_price", "discount_pct", "tax_category", "gst_rate", "cess_rate",
            "hsn_code", "unit", "tax_inclusive", "is_exempt", "tax_effective_from",
            "gst_tax_rate", "woo_tax_class",
        ]
        widgets = {
            "tax_effective_from": forms.DateInput(attrs={"type": "date"}),
        }

    def __init__(self, *args, shop, **kwargs):
        super().__init__(*args, **kwargs)
        self.shop = shop
        from apps.gst.models import GSTTaxRate
        self.fields["gst_tax_rate"].queryset = GSTTaxRate.objects.filter(shop=shop, is_active=True)
        for opt in (
            "tax_category", "cess_rate", "unit", "is_exempt", "tax_effective_from",
            "gst_tax_rate", "tax_inclusive", "product_type", "supplier", "discount_pct", "is_active",
        ):
            if opt in self.fields:
                self.fields[opt].required = False
        # Only this shop's categories & suppliers may be chosen
        self.fields["category"].queryset = Category.objects.filter(shop=shop)
        self.fields["supplier"].queryset = Supplier.objects.filter(shop=shop, is_active=True).order_by("name")
        self.fields["brand"].widget.attrs["list"] = "brand-choices"
        saved_brands = list(Brand.objects.filter(shop=shop).values_list("name", flat=True))
        used_brands = list(Product.objects.filter(shop=shop, is_deleted=False).exclude(brand="").values_list("brand", flat=True).distinct())
        self.brand_choices = sorted({b.strip() for b in [*saved_brands, *used_brands] if b and b.strip()}, key=str.lower)
        if self.instance.pk:
            del self.fields["opening_stock"]

    def clean_tax_category(self):
        return self.cleaned_data.get("tax_category") or "taxable"

    def clean_product_type(self):
        return self.cleaned_data.get("product_type") or Product.ProductType.STANDARD

    def clean_is_active(self):
        if "is_active" in self.data:
            return bool(self.cleaned_data.get("is_active"))
        return self.instance.is_active if self.instance and self.instance.pk else True

    def clean_discount_pct(self):
        val = self.cleaned_data.get("discount_pct")
        if val in (None, ""):
            return 0
        if val < 0 or val > 100:
            raise forms.ValidationError("Discount % must be between 0 and 100.")
        return val

    def clean_image(self):
        f = self.cleaned_data.get("image")
        if not f or not hasattr(f, "size"):
            return f
        ext = Path(f.name).suffix.lower()
        if ext not in ALLOWED_IMAGE_EXTS:
            raise forms.ValidationError("Upload a valid image (.png, .jpg, .jpeg, .webp, .gif).")
        if f.size > 3 * 1024 * 1024:
            raise forms.ValidationError("Product image must be under 3 MB.")
        return f

    def clean_cess_rate(self):
        val = self.cleaned_data.get("cess_rate")
        return 0 if val in (None, "") else val

    def clean_unit(self):
        return (self.cleaned_data.get("unit") or "PCS").strip()

    def detail_fields(self):
        return [self[name] for name in self.fields if name not in self.PRICING_FIELDS]

    def pricing_fields(self):
        return [self[name] for name in self.PRICING_FIELDS if name in self.fields]

    def clean_sku(self):
        sku = self.cleaned_data["sku"].strip()
        same = Product.objects.filter(shop=self.shop, is_deleted=False, sku__iexact=sku)
        if same.exclude(pk=self.instance.pk).exists():
            raise forms.ValidationError("You already have a product with this SKU.")
        return sku

    def clean_barcode(self):
        bc = (self.cleaned_data.get("barcode") or "").strip()
        if bc:
            same = Product.objects.filter(shop=self.shop, is_deleted=False, barcode=bc)
            if same.exclude(pk=self.instance.pk).exists():
                raise forms.ValidationError("Another product in your store already uses this barcode.")
        return bc

    def clean(self):
        data = super().clean()
        mrp = data.get("mrp")
        sell_price = data.get("sell_price")
        if mrp is not None and sell_price is not None and sell_price > mrp:
            self.add_error("sell_price", "Sale price cannot be higher than MRP.")
        return data


class StockForm(TailwindFormMixin, forms.Form):
    qty = forms.DecimalField(label="Quantity (use minus to reduce)", max_digits=10, decimal_places=2)
    note = forms.CharField(max_length=200, required=False)