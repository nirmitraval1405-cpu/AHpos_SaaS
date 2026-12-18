from django import forms

from apps.core.forms import TailwindFormMixin
from .models import Brand, Category, Product


class CategoryForm(TailwindFormMixin, forms.ModelForm):
    class Meta:
        model = Category
        fields = ["name"]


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
    PRICING_FIELDS = ("mrp", "sell_price", "cost_price", "gst_rate", "hsn_code", "woo_tax_class")

    opening_stock = forms.DecimalField(min_value=0, initial=0, required=False)

    class Meta:
        model = Product
        fields = [
            "name", "sku", "barcode", "category", "brand", "product_group",
            "variant", "colour", "size", "weight", "image", "reorder_level",
            "mrp", "sell_price", "cost_price", "gst_rate", "hsn_code", "woo_tax_class",
        ]

    def __init__(self, *args, shop, **kwargs):
        super().__init__(*args, **kwargs)
        self.shop = shop
        # Only this shop's categories may be chosen
        self.fields["category"].queryset = Category.objects.filter(shop=shop)
        self.fields["brand"].widget.attrs["list"] = "brand-choices"
        saved_brands = list(Brand.objects.filter(shop=shop).values_list("name", flat=True))
        used_brands = list(Product.objects.filter(shop=shop).exclude(brand="").values_list("brand", flat=True).distinct())
        self.brand_choices = sorted({b.strip() for b in [*saved_brands, *used_brands] if b and b.strip()}, key=str.lower)
        if self.instance.pk:
            del self.fields["opening_stock"]

    def detail_fields(self):
        return [self[name] for name in self.fields if name not in self.PRICING_FIELDS]

    def pricing_fields(self):
        return [self[name] for name in self.PRICING_FIELDS if name in self.fields]

    def clean_sku(self):
        sku = self.cleaned_data["sku"].strip()
        same = Product.objects.filter(shop=self.shop, sku__iexact=sku)
        if same.exclude(pk=self.instance.pk).exists():
            raise forms.ValidationError("You already have a product with this SKU.")
        return sku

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