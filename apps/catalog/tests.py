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

    def test_barcode_print_svg_crispness_default_portrait_and_pdf_orientation(self):
        svg = render_barcode_svg("8901234567893", "ean13")
        self.assertIn('fill="#000000"', svg)
        self.assertIn('preserveAspectRatio="xMidYMid meet"', svg)
        bars_svg = render_barcode_svg("2001043389310", "code128", show_number=False, bar_width=4, stretch_1d=True)
        self.assertIn('preserveAspectRatio="none"', bars_svg)
        qr_svg = render_barcode_svg("RK001", "qr")
        self.assertIn('shape-rendering="crispEdges"', qr_svg)

        # Code 128C numeric compression should keep module width significantly narrower than Set B
        from .barcode import barcode_bits, barcode_layout_metrics, render_barcode_png_data_url
        import base64
        self.assertLess(len(barcode_bits("2001043389310", "code128")), 135)

        # 203 DPI dot-grid fit checks on 2-inch labels (40mm and 50mm)
        m40 = barcode_layout_metrics("2001043389310", "ean13", label_width_mm=40, dpi=203)
        self.assertTrue(m40["fit_ok"])
        self.assertEqual(m40["module_dots"], 2)
        self.assertGreaterEqual(m40["quiet_mm"], 2.5)
        m50 = barcode_layout_metrics("2001043389310", "ean13", label_width_mm=50, dpi=203)
        self.assertTrue(m50["fit_ok"])
        self.assertEqual(m50["module_dots"], 3)
        m25_dense = barcode_layout_metrics("VERY-LONG-SKU-123456", "code128", label_width_mm=25, dpi=203)
        self.assertFalse(m25_dense["fit_ok"])
        self.assertIn("merging", m25_dense["fit_warning"])

        png_url = render_barcode_png_data_url("2001043389310", "ean13", module_dots=2, quiet_modules=10, bar_height_dots=48)
        self.assertTrue(png_url.startswith("data:image/png;base64,"))
        self.assertTrue(base64.b64decode(png_url.split(",", 1)[1]).startswith(b"\x89PNG\r\n\x1a\n"))

        self.client.force_login(self.owner)
        res = self.client.get(reverse("barcode_labels"))
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, '"orientation": "portrait"')
        self.assertContains(res, "40x30")
        svg_api = self.client.get(reverse("label_barcode_svg") + "?code=2001043389310&type=code128&width_mm=40&dpi=203")
        self.assertEqual(svg_api.status_code, 200)
        api_json = svg_api.json()
        self.assertIn('preserveAspectRatio="xMidYMid meet"', api_json["bars_svg"])
        self.assertTrue(api_json["png_data_url"].startswith("data:image/png;base64,"))
        self.assertTrue(api_json["metrics"]["fit_ok"])

        from .pdf_labels import build_labels_pdf
        item = {
            "name": "Resin Mould",
            "sku": "RM-01",
            "barcode": "8901234567893",
            "sell_price": "250.00",
            "mrp": "300.00",
            "discount_pct": "17",
            "discount_amt": "50.00",
            "gst_rate": "18.00",
        }
        pdf_land = build_labels_pdf([item], {"paper_type": "a4", "orientation": "landscape", "width_mm": 50, "height_mm": 30}, "Test Store")
        self.assertTrue(pdf_land.startswith(b"%PDF-1.4"))
        self.assertIn(b"841.89 595.28", pdf_land)

    def test_adjustable_barcode_settings_persistence_validation_and_isolation(self):
        import base64
        import struct

        self.client.force_login(self.cashier)
        denied = self.client.post(
            reverse("label_save_settings"),
            data=json.dumps({"config": {"barcode_height_mm": 10}}),
            content_type="application/json",
        )
        self.assertEqual(denied.status_code, 403)

        self.client.force_login(self.owner)
        # Reject dimensions that squeeze 13-digit Code 128 below 2 dots/bar on 40mm
        bad = self.client.post(
            reverse("label_save_settings"),
            data=json.dumps({
                "sample_code": "2001043389310",
                "config": {
                    "width_mm": 40, "height_mm": 30, "printer_dpi": 203, "barcode_type": "code128",
                    "barcode_width_mm": 22, "barcode_height_mm": 9, "barcode_scale_pct": 100,
                    "quiet_left_mm": 2.5, "quiet_right_mm": 2.5,
                },
            }),
            content_type="application/json",
        )
        self.assertEqual(bad.status_code, 400)
        self.assertIn("merging", bad.json()["error"])

        # Save valid 2-inch printer profile for HiLabel_2inch
        good = self.client.post(
            reverse("label_save_settings"),
            data=json.dumps({
                "printer_key": "HiLabel_2inch",
                "sample_code": "2001043389310",
                "config": {
                    "width_mm": 40, "height_mm": 30, "printer_dpi": 203, "barcode_type": "code128",
                    "barcode_width_mm": 37, "barcode_height_mm": 10.5, "barcode_scale_pct": 100,
                    "quiet_left_mm": 2.5, "quiet_right_mm": 3.0, "barcode_text_pt": 7.5,
                    "print_density": 6, "print_speed": 2, "show_barcode_number": True,
                },
            }),
            content_type="application/json",
        )
        self.assertEqual(good.status_code, 200)
        self.assertTrue(good.json()["metrics"]["fit_ok"])

        # Reloading with profile cookie/param restores saved values automatically
        page = self.client.get(reverse("barcode_labels") + "?profile=HiLabel_2inch")
        self.assertContains(page, '"barcode_height_mm": 10.5')
        self.assertContains(page, '"quiet_right_mm": 3.0')

        # Generated PNG dimensions match exact 203 DPI integer dot calculations
        svg_res = self.client.get(
            reverse("label_barcode_svg")
            + "?code=2001043389310&type=code128&width_mm=40&height_mm=30&dpi=203&bc_width_mm=37&bc_height_mm=10.5&quiet_left_mm=2.5&quiet_right_mm=3.0"
        )
        self.assertEqual(svg_res.status_code, 200)
        data = svg_res.json()
        raw_png = base64.b64decode(data["png_data_url"].split(",", 1)[1])
        w_px, h_px = struct.unpack("!II", raw_png[16:24])
        self.assertEqual(w_px, data["metrics"]["width_dots"])
        self.assertEqual(h_px, data["metrics"]["bar_height_dots"])

        # Tenant isolation: another shop does not see self.shop's HiLabel_2inch profile
        other_shop = Shop.objects.create(name="Other Label Shop")
        other_owner = User.objects.create_user(username="ol_owner", password="Password123!", shop=other_shop, role=User.Role.OWNER)
        self.client.force_login(other_owner)
        other_page = self.client.get(reverse("barcode_labels") + "?profile=HiLabel_2inch")
        self.assertNotContains(other_page, '"barcode_height_mm": 10.5')

        # Reset back to factory defaults
        self.client.force_login(self.owner)
        rst = self.client.post(
            reverse("label_save_settings"),
            data=json.dumps({"reset": True, "printer_key": "HiLabel_2inch"}),
            content_type="application/json",
        )
        self.assertEqual(rst.status_code, 200)
        self.assertEqual(rst.json()["config"]["barcode_height_mm"], 9.0)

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


class InventoryUpgradeTests(TestCase):
    def setUp(self):
        from apps.tenants.models import Store
        SubscriptionPlan.ensure_defaults()
        self.shop = Shop.objects.create(name="Inventory Hub")
        self.store = Store.for_shop(self.shop)
        self.owner = User.objects.create_user(
            username="inv_owner", password="Password123!", shop=self.shop, role=User.Role.OWNER
        )
        self.cashier = User.objects.create_user(
            username="inv_cashier", password="Password123!", shop=self.shop, role=User.Role.CASHIER
        )
        self.pro_plan = SubscriptionPlan.objects.get(code="pro")

    def _upgrade_to_business(self):
        sub = ShopSubscription.for_shop(self.shop)
        sub.plan = self.pro_plan
        sub.save(update_fields=["plan"])

    def test_category_tree_nesting_delete_guard_and_reorder(self):
        self.client.force_login(self.owner)
        res1 = self.client.post(reverse("category_save"), {"name": "Art Supplies"})
        self.assertEqual(res1.status_code, 200)
        parent_id = res1.json()["id"]

        res2 = self.client.post(reverse("category_save"), {"name": "Resins", "parent_id": parent_id})
        self.assertEqual(res2.status_code, 200)
        child_id = res2.json()["id"]

        # Cycle check: cannot move parent under child
        cyc = self.client.post(reverse("category_save"), {"id": parent_id, "name": "Art Supplies", "parent_id": child_id})
        self.assertEqual(cyc.status_code, 400)

        p = Product.objects.create(shop=self.shop, store=self.store, category_id=child_id, name="Clear Epoxy", sku="CE01", sell_price="500.00")

        # Cannot delete category containing products
        del_fail = self.client.post(reverse("category_delete", args=[child_id]))
        self.assertEqual(del_fail.status_code, 400)

        # Filtering by parent category automatically includes nested child products
        list_res = self.client.get(reverse("products") + f"?category={parent_id}")
        self.assertContains(list_res, "Clear Epoxy")

        # Move products on delete succeeds
        del_ok = self.client.post(reverse("category_delete", args=[child_id]), {"move_to_id": parent_id})
        self.assertEqual(del_ok.status_code, 200)
        p.refresh_from_db()
        self.assertEqual(p.category_id, parent_id)

        # Hide & Reorder endpoints
        hid = self.client.post(reverse("category_toggle_hidden", args=[parent_id]))
        self.assertTrue(hid.json()["is_hidden"])
        ro = self.client.post(
            reverse("category_reorder"),
            data=json.dumps({"items": [{"id": parent_id, "parent_id": None, "sort_order": 5}]}),
            content_type="application/json",
        )
        self.assertEqual(ro.status_code, 200)

    def test_product_lifecycle_soft_delete_restore_duplicate_and_safe_purge(self):
        from apps.sales.models import Sale, SaleItem
        from .models import ProductAuditLog, StockMovement
        import uuid

        self._upgrade_to_business()
        p_used = Product.objects.create(shop=self.shop, store=self.store, name="Sold Item", sku="SI-1", sell_price="100.00")
        p_unused = Product.objects.create(shop=self.shop, store=self.store, name="Unused Item", sku="UI-1", sell_price="50.00")
        sale = Sale.objects.create(
            shop=self.shop, store=self.store, invoice_no="INV-001", key=uuid.uuid4(),
            user=self.owner, subtotal="100.00", tax="0.00", total="100.00",
        )
        SaleItem.objects.create(sale=sale, product=p_used, qty="1.00", price="100.00", gst_rate="0.00")

        self.client.force_login(self.owner)
        # Duplicate product
        dup_res = self.client.post(reverse("product_duplicate", args=[p_used.pk]), follow=True)
        self.assertEqual(dup_res.status_code, 200)
        self.assertTrue(Product.objects.filter(shop=self.shop, sku="SI-1-COPY").exists())

        # Toggle active
        tog = self.client.post(reverse("product_toggle_active", args=[p_unused.pk]), HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertFalse(tog.json()["is_active"])

        # Soft delete & Restore
        self.client.post(reverse("product_delete", args=[p_used.pk]))
        p_used.refresh_from_db()
        self.assertTrue(p_used.is_deleted)
        self.assertNotContains(self.client.get(reverse("products"), HTTP_HX_REQUEST="true"), f">{p_used.name}<")
        self.assertContains(self.client.get(reverse("products") + "?tab=trash", HTTP_HX_REQUEST="true"), f">{p_used.name}<")

        # Purge blocked for p_used (historical SaleItem), allowed for p_unused
        self.client.post(reverse("product_batch_action"), {"product_ids": [p_used.pk, p_unused.pk], "batch_action": "purge"})
        self.assertTrue(Product.objects.filter(pk=p_used.pk).exists())
        self.assertFalse(Product.objects.filter(pk=p_unused.pk).exists())

        # Restore p_used
        self.client.post(reverse("product_restore", args=[p_used.pk]))
        p_used.refresh_from_db()
        self.assertFalse(p_used.is_deleted)
        self.assertTrue(ProductAuditLog.objects.filter(shop=self.shop, action="product.restore").exists())

    def test_product_merge_and_subscription_restrictions(self):
        from apps.sales.models import Sale, SaleItem
        from .models import StockMovement
        import uuid

        p_src = Product.objects.create(shop=self.shop, store=self.store, name="Resin A", sku="RA1", sell_price="300.00")
        p_tgt = Product.objects.create(shop=self.shop, store=self.store, name="Resin Main", sku="RM1", sell_price="300.00")
        StockMovement.objects.create(shop=self.shop, store=self.store, product=p_src, qty="5.00", kind="opening")
        sale = Sale.objects.create(
            shop=self.shop, store=self.store, invoice_no="INV-M1", key=uuid.uuid4(),
            user=self.owner, subtotal="300.00", tax="0.00", total="300.00",
        )
        si = SaleItem.objects.create(sale=sale, product=p_src, qty="1.00", price="300.00", gst_rate="0.00")

        self.client.force_login(self.owner)
        # Blocked on Starter plan
        blocked = self.client.post(
            reverse("product_merge"),
            data=json.dumps({"target_id": p_tgt.pk, "source_ids": [p_src.pk]}),
            content_type="application/json",
        )
        self.assertEqual(blocked.status_code, 403)

        # Allowed on Business plan and preserves transactions
        self._upgrade_to_business()
        ok = self.client.post(
            reverse("product_merge"),
            data=json.dumps({"target_id": p_tgt.pk, "source_ids": [p_src.pk]}),
            content_type="application/json",
        )
        self.assertEqual(ok.status_code, 200)
        si.refresh_from_db()
        p_src.refresh_from_db()
        self.assertEqual(si.product_id, p_tgt.pk)
        self.assertTrue(p_src.is_deleted)
        self.assertEqual(p_src.merged_into_id, p_tgt.pk)
        self.assertEqual(p_tgt.stock_for_store(self.store), 5)

    def test_search_filter_sort_pagination_and_bulk_stock_preview(self):
        from .models import StockMovement

        self._upgrade_to_business()
        sup = Supplier.objects.create(shop=self.shop, name="ChemCorp")
        p1 = Product.objects.create(shop=self.shop, store=self.store, supplier=sup, name="Alpha Paint", sku="AP1", sell_price="150.00", gst_rate="18.00", cost_price="100.00")
        p2 = Product.objects.create(shop=self.shop, store=self.store, name="Zeta Glue", sku="ZG1", sell_price="80.00", gst_rate="5.00", cost_price="50.00")
        StockMovement.objects.create(shop=self.shop, store=self.store, product=p1, qty="10.00", kind="opening")

        self.client.force_login(self.owner)
        res = self.client.get(reverse("products") + f"?supplier={sup.pk}&gst=18&sort=-sell_price&per_page=25", HTTP_HX_REQUEST="true")
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "Alpha Paint")
        self.assertNotContains(res, "ZG1")

        # Bulk preview + Bulk stock adjustment via ledger
        prev = self.client.post(reverse("product_batch_action"), {
            "product_ids": [p1.pk], "batch_action": "adjust_stock", "stock_mode": "add", "stock_qty": "4", "preview": "1",
        })
        self.assertEqual(prev.status_code, 200)
        self.assertEqual(prev.json()["preview"][0]["after"], "14.00 (+4.00)")

        self.client.post(reverse("product_batch_action"), {
            "product_ids": [p1.pk], "batch_action": "adjust_stock", "stock_mode": "add", "stock_qty": "4", "stock_note": "Audit add",
        })
        self.assertEqual(p1.stock_for_store(self.store), 14)

    def test_import_csv_excel_and_export_print_maintenance_and_isolation(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        from .exports import build_products_xlsx

        self._upgrade_to_business()
        p = Product.objects.create(shop=self.shop, store=self.store, name="Widget One", sku="W-100", sell_price="120.00", cost_price="70.00", gst_rate="18.00")

        # Image upload security check rejects .html
        self.client.force_login(self.owner)
        bad_img = SimpleUploadedFile("xss.html", b"<script>alert(1)</script>", content_type="text/html")
        bad_res = self.client.post(reverse("product_add"), {"name": "Bad", "sku": "BAD1", "sell_price": "10", "image": bad_img})
        self.assertEqual(bad_res.status_code, 200)
        self.assertFalse(Product.objects.filter(shop=self.shop, sku="BAD1").exists())

        # Export CSV / XLSX / PDF & Print Preview
        self.assertEqual(self.client.get(reverse("product_export") + "?format=csv").status_code, 200)
        xlsx_res = self.client.get(reverse("product_export") + "?format=xlsx&cols=name&cols=sku&cols=sell_price")
        self.assertEqual(xlsx_res.status_code, 200)
        self.assertTrue(xlsx_res.content[:2] == b"PK")
        pdf_res = self.client.get(reverse("product_export") + "?format=pdf")
        self.assertEqual(pdf_res.status_code, 200)
        self.assertTrue(pdf_res.content.startswith(b"%PDF-1.4"))
        self.assertContains(self.client.get(reverse("product_print")), "Widget One")

        # Import Excel (.xlsx) preview + confirm
        class _Row:
            name, sku, barcode = "Excel Imported Item", "XLS-01", "8901234567890"
            category = type("C", (), {"name": "ImportedCat"})()
            brand, supplier = "ExcelBrand", None
            get_product_type_display = lambda self: "Standard"
            cost_price, sell_price, mrp = "40.00", "90.00", "110.00"
            discount_pct, gst_rate, hsn_code, stock = "0", "18.00", "390730", "12"
            is_deleted, is_active = False, True
        xlsx_bytes = build_products_xlsx([_Row()], ["name", "sku", "barcode", "category", "brand", "cost_price", "sell_price", "mrp", "gst_rate", "hsn_code", "stock"])
        up = SimpleUploadedFile("import.xlsx", xlsx_bytes, content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        prev_res = self.client.post(reverse("product_import"), {"stage": "upload", "mode": "upsert", "import_file": up})
        self.assertContains(prev_res, "Excel Imported Item")
        conf_res = self.client.post(reverse("product_import"), {
            "stage": "confirm", "mode": "upsert",
            "map_name": "0", "map_sku": "1", "map_barcode": "2", "map_category": "3", "map_brand": "4",
            "map_cost_price": "5", "map_sell_price": "6", "map_mrp": "7", "map_gst_rate": "8", "map_hsn_code": "9", "map_opening_stock": "10",
        })
        self.assertContains(conf_res, "Import Completed")
        imp_prod = Product.objects.get(shop=self.shop, sku="XLS-01")
        self.assertEqual(imp_prod.stock_for_store(self.store), 12)

        # Maintenance, Valuation & Activity pages
        self.assertEqual(self.client.get(reverse("product_maintenance") + "?tab=valuation").status_code, 200)
        self.assertEqual(self.client.get(reverse("product_maintenance") + "?tab=diagnostics").status_code, 200)
        self.assertContains(self.client.get(reverse("product_activity")), "XLS-01")

        # Labels page defaults to zero-load (empty INIT_PRODUCTS), while search returns matches on demand
        zero_lbl = self.client.get(reverse("barcode_labels"))
        self.assertContains(zero_lbl, "const INIT_PRODUCTS = [];")
        lbl_search = self.client.get(reverse("label_search_products") + "?q=Excel+Imported")
        self.assertEqual(lbl_search.status_code, 200)
        self.assertEqual(lbl_search.json()["products"][0]["sku"], "XLS-01")

        # Tenant isolation + Cashier role permissions
        other_shop = Shop.objects.create(name="Rival Shop")
        other_owner = User.objects.create_user(username="rival", password="Password123!", shop=other_shop, role=User.Role.OWNER)
        self.client.force_login(other_owner)
        self.assertEqual(self.client.get(reverse("product_detail", args=[p.pk])).status_code, 404)
        self.assertEqual(self.client.post(reverse("product_delete", args=[p.pk])).status_code, 404)

        self.client.force_login(self.cashier)
        self.assertEqual(self.client.get(reverse("product_export")).status_code, 403)
        self.assertEqual(self.client.get(reverse("product_import")).status_code, 403)
        self.assertEqual(self.client.post(reverse("product_delete", args=[p.pk])).status_code, 403)

    def test_import_existing_sku_into_second_branch_links_product_and_stock(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        from apps.tenants.models import Store

        self._upgrade_to_business()
        main_prod = Product.objects.create(
            shop=self.shop, store=self.store, name="Canvas 8x8", sku="CANVAS-8X8", sell_price="200.00"
        )
        zero_prod = Product.objects.create(
            shop=self.shop, store=self.store, name="Brush Set", sku="BRUSH-01", sell_price="120.00"
        )
        rajkot = Store.objects.create(shop=self.shop, name="Rajkot Branch", code="RJT01", is_main=False)

        # Initially neither main-branch product appears in Rajkot Branch
        self.assertFalse(Product.objects.for_store(rajkot).filter(pk=main_prod.pk).exists())
        self.assertFalse(Product.objects.for_store(rajkot).filter(pk=zero_prod.pk).exists())

        # Switch active branch in session to Rajkot Branch and import CSV containing those SKUs
        self.client.force_login(self.owner)
        sess = self.client.session
        sess["active_store_id"] = rajkot.pk
        sess.save()

        csv_body = (
            "Product Name,SKU,Selling Price,Opening Stock\n"
            "Canvas 8x8,CANVAS-8X8,210.00,8\n"
            "Brush Set,BRUSH-01,120.00,0\n"
        ).encode("utf-8")
        up = SimpleUploadedFile("rajkot.csv", csv_body, content_type="text/csv")
        prev_res = self.client.post(reverse("product_import"), {"stage": "upload", "mode": "upsert", "import_file": up})
        self.assertContains(prev_res, "Links to Rajkot Branch")

        conf_res = self.client.post(reverse("product_import"), {
            "stage": "confirm", "mode": "upsert",
            "map_name": "0", "map_sku": "1", "map_sell_price": "2", "map_opening_stock": "3",
        })
        self.assertContains(conf_res, "Import Completed")

        # Both products now appear in Rajkot Branch product list with isolated branch stock
        self.assertTrue(Product.objects.for_store(rajkot).filter(pk=main_prod.pk).exists())
        self.assertTrue(Product.objects.for_store(rajkot).filter(pk=zero_prod.pk).exists())
        self.assertEqual(main_prod.stock_for_store(rajkot), 8)
        self.assertEqual(zero_prod.stock_for_store(rajkot), 0)
        self.assertEqual(main_prod.stock_for_store(self.store), 0)
        prod_list = self.client.get(reverse("products"))
        self.assertContains(prod_list, "Canvas 8x8")
        self.assertContains(prod_list, "Brush Set")

        # Re-importing updates existing branch stock and matches by barcode when SKU changes
        bc_prod = Product.objects.create(
            shop=self.shop, store=self.store, name="Water Colour", sku="1010736",
            barcode="8901425000212", sell_price="180.00",
        )
        csv_body2 = (
            "Product Name,SKU,Barcode,Selling Price,Opening Stock\n"
            "Canvas 8x8,CANVAS-8X8,,225.00,15\n"
            "Water Colour Updated,ART-09984,8901425000212,195.00,4\n"
        ).encode("utf-8")
        up2 = SimpleUploadedFile("rajkot2.csv", csv_body2, content_type="text/csv")
        prev2 = self.client.post(reverse("product_import"), {"stage": "upload", "mode": "upsert", "import_file": up2})
        self.assertNotContains(prev2, "already assigned")
        conf2 = self.client.post(reverse("product_import"), {
            "stage": "confirm", "mode": "upsert",
            "map_name": "0", "map_sku": "1", "map_barcode": "2", "map_sell_price": "3", "map_opening_stock": "4",
        })
        self.assertContains(conf2, "Import Completed")
        main_prod.refresh_from_db()
        bc_prod.refresh_from_db()
        self.assertEqual(str(main_prod.sell_price), "225.00")
        self.assertEqual(main_prod.stock_for_store(rajkot), 15)
        self.assertEqual(bc_prod.sku, "ART-09984")
        self.assertEqual(bc_prod.stock_for_store(rajkot), 4)
        self.assertEqual(bc_prod.stock_for_store(self.store), 0)

