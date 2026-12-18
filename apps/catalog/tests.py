import json
from datetime import date
from django.test import TestCase
from django.urls import reverse

from apps.accounts.models import User
from apps.parties.models import Supplier
from apps.purchases.models import Purchase, PurchaseItem
from apps.settings_app.models import ShopSubscription, SubscriptionPlan
from apps.tenants.models import Shop
from .barcode import (
    code128b_svg,
    ean8_check_digit,
    ean13_check_digit,
    generate_ean8,
    generate_ean13,
    generate_upca,
    render_barcode_svg,
    upca_check_digit,
    validate_barcode,
)
from .forms import ProductForm
from .models import Brand, Category, LabelTemplate, Product


class BarcodeTests(TestCase):
    def setUp(self):
        self.shop = Shop.objects.create(name="Test Shop")
        self.owner = User.objects.create_user(
            username="owner", password="Password123!", shop=self.shop, role=User.Role.OWNER
        )
        self.cashier = User.objects.create_user(
            username="cashier", password="Password123!", shop=self.shop, role=User.Role.CASHIER
        )
        self.product = Product.objects.create(
            shop=self.shop, name="Resin Kit", sku="RK001", sell_price="450.00"
        )

    def test_generate_ean13_has_valid_check_digit(self):
        code = generate_ean13(self.shop.id)
        self.assertEqual(len(code), 13)
        self.assertTrue(code.isdigit())
        self.assertEqual(code[-1], ean13_check_digit(code[:12]))

    def test_code128b_svg_renders_svg(self):
        svg = code128b_svg("2001123456789")
        self.assertIn("<svg", svg)
        self.assertIn("2001123456789", svg)

    def test_barcode_generate_endpoint_permissions(self):
        self.client.force_login(self.cashier)
        res = self.client.get(reverse("barcode_generate"))
        self.assertEqual(res.status_code, 403)

        self.client.force_login(self.owner)
        res = self.client.get(reverse("barcode_generate"))
        self.assertEqual(res.status_code, 200)
        code = res.json()["barcode"]
        self.assertEqual(len(code), 13)
        self.assertTrue(code.isdigit())

    def test_product_list_renders_table_and_barcode_action(self):
        self.client.force_login(self.owner)
        res = self.client.get(reverse("products"))
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "<table")
        self.assertContains(res, "Resin Kit")
        self.assertContains(res, "Generate")

    def test_product_barcode_post_saves_and_renders_svg(self):
        self.client.force_login(self.owner)
        res = self.client.post(reverse("product_barcode", args=[self.product.pk]), follow=True)
        self.assertEqual(res.status_code, 200)
        self.product.refresh_from_db()
        self.assertEqual(len(self.product.barcode), 13)
        self.assertContains(res, "<svg")
        self.assertContains(res, self.product.barcode)

    def test_pricing_and_tax_fields_and_mrp_validation(self):
        base = {
            "name": "Paint Set",
            "sku": "PS001",
            "mrp": "320.00",
            "sell_price": "350.00",
            "cost_price": "160.00",
            "gst_rate": "0.00",
            "hsn_code": "3213",
            "woo_tax_class": "reduced-rate",
            "reorder_level": "5",
        }
        invalid_form = ProductForm(base, shop=self.shop)
        self.assertFalse(invalid_form.is_valid())
        self.assertIn("sell_price", invalid_form.errors)

        valid_form = ProductForm({**base, "sell_price": "288.00"}, shop=self.shop)
        self.assertTrue(valid_form.is_valid())
        product = valid_form.save(commit=False)
        product.shop = self.shop
        product.save()
        self.assertEqual(str(product.mrp), "320.00")
        self.assertEqual(product.hsn_code, "3213")
        self.assertEqual(product.woo_tax_class, "reduced-rate")

    def test_product_add_renders_pricing_and_tax_section(self):
        self.client.force_login(self.owner)
        res = self.client.get(reverse("product_add"))
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "Pricing &amp; tax")
        self.assertContains(res, "HSN code")
        self.assertContains(res, "Woo tax class")

    def test_barcode_formats_check_digits_and_qr_svg(self):
        e13 = generate_ean13(self.shop.id)
        e8 = generate_ean8(self.shop.id)
        u12 = generate_upca(self.shop.id)
        self.assertTrue(validate_barcode(e13, "ean13")[0])
        self.assertEqual(e8[-1], ean8_check_digit(e8[:7]))
        self.assertTrue(validate_barcode(e8, "ean8")[0])
        self.assertEqual(u12[-1], upca_check_digit(u12[:11]))
        self.assertTrue(validate_barcode(u12, "upc_a")[0])
        self.assertFalse(validate_barcode("1234567890129", "ean13")[0])

        for fmt, val in (("ean13", e13), ("ean8", e8), ("upc_a", u12), ("code128", "RK001"), ("qr", "RK001")):
            svg = render_barcode_svg(val, fmt)
            self.assertIn("<svg", svg)
            self.assertIn(val, svg)

    def test_label_studio_bulk_generation_duplicate_prevention_pdf_and_templates(self):
        cat = Category.objects.create(shop=self.shop, name="Resins")
        p2 = Product.objects.create(
            shop=self.shop, category=cat, name="Hardener", sku="HD001", barcode="8901234567893",
            sell_price="600.00", mrp="750.00", brand="Arty", weight="500g",
        )
        p3 = Product.objects.create(
            shop=self.shop, category=cat, name="Mould", sku="ML001", sell_price="180.00",
        )
        other_shop = Shop.objects.create(name="Other")
        other_prod = Product.objects.create(shop=other_shop, name="Secret", sku="S1", sell_price="100")
        other_owner = User.objects.create_user(
            username="other_owner", password="Password123!", shop=other_shop, role=User.Role.OWNER
        )

        # Starter plan blocks bulk generation, PDF export, and custom templates
        self.client.force_login(self.owner)
        res_page = self.client.get(reverse("barcode_labels"))
        self.assertEqual(res_page.status_code, 200)
        self.assertContains(res_page, "Barcode &amp; Price Tag Printing")

        bulk_blocked = self.client.post(
            reverse("label_generate_barcodes"),
            data=json.dumps({"product_ids": [self.product.pk, p3.pk], "barcode_type": "ean13"}),
            content_type="application/json",
        )
        self.assertEqual(bulk_blocked.status_code, 403)

        pdf_blocked = self.client.post(
            reverse("label_export_pdf"),
            data=json.dumps({"items": [{"id": p2.pk, "qty": 2}], "config": {}}),
            content_type="application/json",
        )
        self.assertEqual(pdf_blocked.status_code, 403)

        # Upgrade to Pro plan -> bulk generation, PDF (A4 & thermal), and templates work
        SubscriptionPlan.ensure_defaults()
        pro = SubscriptionPlan.objects.get(code="pro")
        sub = ShopSubscription.for_shop(self.shop)
        sub.plan = pro
        sub.save()

        # Bulk generate preserves existing p2.barcode and fills self.product & p3
        bulk_ok = self.client.post(
            reverse("label_generate_barcodes"),
            data=json.dumps({"product_ids": [self.product.pk, p2.pk, p3.pk], "barcode_type": "ean13"}),
            content_type="application/json",
        )
        self.assertEqual(bulk_ok.status_code, 200)
        self.assertEqual(len(bulk_ok.json()["updated"]), 2)
        p2.refresh_from_db()
        self.assertEqual(p2.barcode, "8901234567893")

        # Duplicate barcode in same shop is rejected
        dup = self.client.post(
            reverse("label_update_barcode"),
            data=json.dumps({"product_id": p3.pk, "barcode": p2.barcode, "barcode_type": "ean13"}),
            content_type="application/json",
        )
        self.assertEqual(dup.status_code, 400)

        # Export A4 PDF & Thermal PDF
        for paper in ("a4", "thermal"):
            pdf_res = self.client.post(
                reverse("label_export_pdf"),
                data=json.dumps({
                    "items": [{"id": self.product.pk, "qty": 2}, {"id": p2.pk, "qty": 3}],
                    "config": {"paper_type": paper, "width_mm": 50, "height_mm": 30, "cols": 3, "rows": 8, "barcode_type": "ean13"},
                }),
                content_type="application/json",
            )
            self.assertEqual(pdf_res.status_code, 200)
            self.assertEqual(pdf_res["Content-Type"], "application/pdf")
            self.assertTrue(pdf_res.content.startswith(b"%PDF-1.4"))

        # Save template
        tpl_res = self.client.post(
            reverse("label_save_template"),
            data=json.dumps({"name": "Shelf 50x30", "config": {"width_mm": 50, "height_mm": 30}}),
            content_type="application/json",
        )
        self.assertEqual(tpl_res.status_code, 200)
        self.assertTrue(LabelTemplate.objects.filter(shop=self.shop, name="Shelf 50x30").exists())

        # Purchase pre-selection works
        sup = Supplier.objects.create(shop=self.shop, name="S1")
        purch = Purchase.objects.create(shop=self.shop, supplier=sup, date=date.today(), total="100")
        PurchaseItem.objects.create(purchase=purch, product=p2, qty=4, cost_price="50")
        purch_res = self.client.get(reverse("barcode_labels") + f"?purchase={purch.pk}")
        self.assertEqual(purch_res.status_code, 200)

        # Cashier permission check: can view labels, blocked from generate/modify/pdf/templates
        self.client.force_login(self.cashier)
        self.assertEqual(self.client.get(reverse("barcode_labels")).status_code, 200)
        self.assertEqual(
            self.client.post(reverse("label_generate_barcodes"), data=json.dumps({"product_ids": [p3.pk]}), content_type="application/json").status_code,
            403,
        )
        self.assertEqual(
            self.client.post(reverse("label_export_pdf"), data=json.dumps({"items": [{"id": p2.pk, "qty": 1}]}), content_type="application/json").status_code,
            403,
        )

        # Cross-tenant isolation: other_owner cannot update self.shop product barcode or export it
        self.client.force_login(other_owner)
        self.assertEqual(
            self.client.post(
                reverse("label_update_barcode"),
                data=json.dumps({"product_id": p2.pk, "barcode": "123456", "barcode_type": "code128"}),
                content_type="application/json",
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(
                reverse("label_export_pdf"),
                data=json.dumps({"items": [{"id": p2.pk, "qty": 1}]}),
                content_type="application/json",
            ).status_code,
            403,
        )
        other_prod_res = self.client.get(reverse("barcode_labels"))
        self.assertNotContains(other_prod_res, "Hardener")

        # Clicking Barcode from product list routes to /products/labels/?product=<id> with preselection
        self.client.force_login(self.owner)
        prod_list_res = self.client.get(reverse("products"))
        self.assertContains(prod_list_res, f"{reverse('barcode_labels')}?product={p2.pk}")
        pre_res = self.client.get(f"{reverse('barcode_labels')}?product={p2.pk}")
        self.assertContains(pre_res, f"previewProductId: {p2.pk}")

    def test_brand_management_in_inventory_and_isolation(self):
        other_shop = Shop.objects.create(name="Other Brand Shop")
        other_owner = User.objects.create_user(username="ob_owner", password="Password123!", shop=other_shop, role=User.Role.OWNER)
        other_brand = Brand.objects.create(shop=other_shop, name="HiddenBrand")

        self.client.force_login(self.owner)
        res = self.client.post(reverse("brands"), {"name": "UniqueBrandX"}, follow=True)
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "UniqueBrandX")
        self.assertNotContains(res, "HiddenBrand")
        self.assertContains(res, reverse("brands"))

        # Duplicate blocked per shop
        dup = self.client.post(reverse("brands"), {"name": "uniquebrandx"})
        self.assertEqual(dup.status_code, 200)
        self.assertEqual(Brand.objects.filter(shop=self.shop).count(), 1)

        # Appears in barcode labels brand list and product form datalist
        self.assertContains(self.client.get(reverse("barcode_labels")), "UniqueBrandX")
        self.assertContains(self.client.get(reverse("product_add")), "UniqueBrandX")

        # Cannot delete another shop's brand
        self.assertEqual(self.client.post(reverse("brand_delete", args=[other_brand.pk])).status_code, 404)
        self.client.force_login(other_owner)
        self.assertEqual(self.client.get(reverse("brands")).status_code, 200)
        self.assertNotContains(self.client.get(reverse("brands")), "UniqueBrandX")

    def test_catalog_grid_view_and_batch_actions(self):
        cat = Category.objects.create(shop=self.shop, name="Resins")
        p_a = Product.objects.create(shop=self.shop, name="Batch Item A", sku="BA1", sell_price="100.00", mrp="150.00")
        p_b = Product.objects.create(shop=self.shop, name="Batch Item B", sku="BB1", sell_price="200.00", mrp="220.00")

        self.client.force_login(self.owner)
        grid_res = self.client.get(reverse("products") + "?view=grid")
        self.assertEqual(grid_res.status_code, 200)
        self.assertContains(grid_res, "Batch Item A")

        # Batch set category, brand, and price increase capped at MRP
        self.client.post(reverse("product_batch_action"), {
            "product_ids": [p_a.pk, p_b.pk],
            "batch_action": "set_category",
            "category_id": cat.pk,
        })
        self.client.post(reverse("product_batch_action"), {
            "product_ids": [p_a.pk, p_b.pk],
            "batch_action": "set_brand",
            "brand_name": "ArtyPro",
        })
        self.client.post(reverse("product_batch_action"), {
            "product_ids": [p_a.pk, p_b.pk],
            "batch_action": "adjust_price",
            "price_mode": "pct_up",
            "price_value": "20",
        })
        p_a.refresh_from_db()
        p_b.refresh_from_db()
        self.assertEqual(p_a.category_id, cat.pk)
        self.assertEqual(p_b.brand, "ArtyPro")
        self.assertEqual(str(p_a.sell_price), "120.00")
        self.assertEqual(str(p_b.sell_price), "220.00")  # capped at MRP 220.00

        # Cashier blocked from batch edit
        self.client.force_login(self.cashier)
        self.assertEqual(
            self.client.post(reverse("product_batch_action"), {"product_ids": [p_a.pk], "batch_action": "set_brand"}).status_code,
            403,
        )
