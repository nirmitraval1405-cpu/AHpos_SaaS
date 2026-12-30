import json
import uuid
from decimal import Decimal
from unittest.mock import patch

from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse

from apps.accounts.models import User
from apps.catalog.models import Category, Product, StockMovement
from apps.parties.models import Customer
from apps.sales.models import Sale
from apps.tenants.models import Shop, Store
from .doc_services import (
    DEFAULT_RECEIPT_CONFIG,
    get_effective_doc_config,
    render_whatsapp_template,
)
from .models import DocumentTemplate


class DocumentCustomizationTests(TestCase):
    def setUp(self):
        cache.clear()
        self.shop = Shop.objects.create(name="Artyflakes Art", gst_no="24ABCDE1234F1Z5", phone="9876543210")
        self.other_shop = Shop.objects.create(name="Competitor Retail")
        self.main_store = Store.for_shop(self.shop)
        self.branch_store = Store.objects.create(shop=self.shop, name="Rajkot Branch", code="RJT", is_main=False)
        self.other_store = Store.for_shop(self.other_shop)

        self.owner = User.objects.create_user(
            username="doc_owner", password="Password123!", shop=self.shop, role=User.Role.OWNER,
        )
        self.cashier = User.objects.create_user(
            username="doc_cashier", password="Password123!", shop=self.shop, role=User.Role.CASHIER,
            store=self.main_store,
        )
        self.branch_mgr = User.objects.create_user(
            username="rjt_doc_mgr", password="Password123!", shop=self.shop, role=User.Role.MANAGER,
            store=self.branch_store, module_permissions={"settings": True, "sales": True},
        )
        self.other_owner = User.objects.create_user(
            username="other_doc_owner", password="Password123!", shop=self.other_shop, role=User.Role.OWNER,
        )

        self.cat = Category.objects.create(shop=self.shop, name="Resin")
        self.product = Product.objects.create(
            shop=self.shop, category=self.cat,
            name="Clear Epoxy 1L", sku="EPX01", hsn_code="390730",
            sell_price=Decimal("1180.00"),
            gst_rate=Decimal("18.00"),
        )
        StockMovement.objects.create(
            shop=self.shop, store=self.main_store, product=self.product,
            qty=Decimal("20.00"), kind="opening",
        )
        self.customer = Customer.objects.create(
            shop=self.shop, store=self.main_store, name="Aarav Patel",
            phone="9898989898", credit_balance=Decimal("500.00"),
        )

    def test_permissions_and_sections_load(self):
        self.client.force_login(self.owner)
        for sec in ("receipt", "invoice", "quotation", "whatsapp", "branding", "preview"):
            res = self.client.get(reverse("document_customization_section", args=[sec]))
            self.assertEqual(res.status_code, 200, f"Section {sec} failed")

        # Cashier does not have settings access
        self.client.force_login(self.cashier)
        self.assertEqual(self.client.get(reverse("document_customization")).status_code, 403)
        self.assertEqual(
            self.client.post(
                reverse("doc_custom_save"),
                data=json.dumps({"section": "receipt", "config": {}}),
                content_type="application/json",
            ).status_code,
            403,
        )

    def test_receipt_customization_and_disable_fallback(self):
        self.client.force_login(self.owner)
        res = self.client.post(
            reverse("doc_custom_save"),
            data=json.dumps({
                "store_id": self.main_store.pk,
                "section": "receipt",
                "flags": {"receipt": True},
                "config": {
                    "template_preset": "detailed_gst",
                    "width": "58mm",
                    "font_size": 11,
                    "business_name_size": 15,
                    "header_text": "<script>alert(1)</script>Festival Sale!",
                    "footer_text": "Line 1\nLine 2 Return within 7 days",
                    "thank_you_message": "Dhanyawad!",
                    "show_sku": True,
                    "show_hsn": True,
                    "show_loyalty_points": True,
                    "bold_totals": True,
                },
            }),
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 200)
        eff = get_effective_doc_config(self.shop, self.main_store)
        self.assertEqual(eff["receipt"]["width"], "58mm")
        self.assertEqual(eff["receipt"]["header_text"], "Festival Sale!")
        self.assertIn("Line 2 Return within 7 days", eff["receipt"]["footer_text"])
        self.assertNotIn("<script>", eff["receipt"]["header_text"])

        # Disabling receipt customization falls back cleanly without breaking custom config storage
        res2 = self.client.post(
            reverse("doc_custom_save"),
            data=json.dumps({
                "store_id": self.main_store.pk,
                "section": "flags",
                "flags": {"receipt": False},
            }),
            content_type="application/json",
        )
        self.assertEqual(res2.status_code, 200)
        eff_disabled = get_effective_doc_config(self.shop, self.main_store)
        self.assertFalse(eff_disabled["flags"]["receipt"])
        self.assertEqual(eff_disabled["receipt"]["template_preset"], DEFAULT_RECEIPT_CONFIG["template_preset"])
        # Re-check POS renders cleanly
        pos_res = self.client.get(reverse("pos"))
        self.assertEqual(pos_res.status_code, 200)
        self.assertIn("doc_custom_json", pos_res.context)

    def test_invoice_customization_preserves_gst_math_and_exports_pdf(self):
        self.client.force_login(self.owner)
        # Configure Modern Business landscape invoice
        res = self.client.post(
            reverse("doc_custom_save"),
            data=json.dumps({
                "store_id": self.main_store.pk,
                "section": "invoice",
                "config": {
                    "template_preset": "modern_business",
                    "orientation": "landscape",
                    "invoice_title": "GST TAX INVOICE",
                    "table_style": "striped",
                    "primary_color": "#0f766e",
                    "secondary_color": "#134e4a",
                    "bank_details": "HDFC Bank · Acct 123456 · IFSC HDFC0001",
                    "signature_label": "Director Signature",
                    "show_shipping_address": True,
                },
            }),
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 200)

        # Complete a checkout via POS
        checkout = self.client.post(
            reverse("checkout"),
            data=json.dumps({
                "key": str(uuid.uuid4()),
                "items": [{"product": self.product.pk, "qty": 1}],
                "payments": [{"mode": "cash", "amount": 1180}],
                "customer": self.customer.pk,
            }),
            content_type="application/json",
        )
        self.assertEqual(checkout.status_code, 200)
        payload = checkout.json()
        sale = Sale.objects.get(pk=payload["id"])
        # 1180 inclusive @ 18% -> subtotal 1180.00, tax 180.00, total 1180.00 (unaltered by invoice customization)
        self.assertEqual(sale.subtotal, Decimal("1180.00"))
        self.assertEqual(sale.tax, Decimal("180.00"))
        self.assertEqual(sale.total, Decimal("1180.00"))
        self.assertIn("web.whatsapp.com/send/", payload["whatsapp_url"])

        # Sale detail page & PDF export render cleanly
        detail_res = self.client.get(reverse("sale_detail", args=[sale.pk]))
        self.assertEqual(detail_res.status_code, 200)
        self.assertContains(detail_res, "HDFC Bank")
        pdf_res = self.client.get(reverse("sale_invoice_pdf", args=[sale.pk]))
        self.assertEqual(pdf_res.status_code, 200)
        self.assertEqual(pdf_res["Content-Type"], "application/pdf")

    def test_whatsapp_templates_placeholders_and_customer_links(self):
        self.client.force_login(self.owner)
        # Reject unknown placeholder or wrong-category placeholder
        bad = self.client.post(
            reverse("doc_whatsapp_save"),
            data=json.dumps({
                "store_id": self.main_store.pk,
                "category": "due_reminder",
                "action": "save",
                "body": "Hi {{customer_name}}, invalid {{secret_key}} due {{balance_amount}}",
            }),
            content_type="application/json",
        )
        self.assertEqual(bad.status_code, 400)

        # Save valid reminder template
        ok = self.client.post(
            reverse("doc_whatsapp_save"),
            data=json.dumps({
                "store_id": self.main_store.pk,
                "category": "due_reminder",
                "action": "save",
                "title": "Friendly Udhar Reminder",
                "body": "Namaste {{customer_name}}, balance Rs {{balance_amount}} at {{business_name}}.",
                "is_enabled": True,
                "trigger_mode": "both",
            }),
            content_type="application/json",
        )
        self.assertEqual(ok.status_code, 200)

        # Missing placeholder falls back to empty string safely, and no SSTI/template execution
        rendered = render_whatsapp_template("Hello {{customer_name}} {{unknown}} {% if 1 %}", {"customer_name": "Riya"})
        self.assertEqual(rendered, "Hello Riya  {% if 1 %}")

        # Customer due list & statement show customized WhatsApp links
        due_res = self.client.get(reverse("customers_due"))
        self.assertEqual(due_res.status_code, 200)
        self.assertContains(due_res, "https://web.whatsapp.com/send/?phone=919898989898")
        self.assertContains(due_res, "Namaste")

        stmt_res = self.client.get(reverse("customers_statement", args=[self.customer.pk]))
        self.assertEqual(stmt_res.status_code, 200)
        self.assertTrue(stmt_res.context["wa_due_url"].startswith("https://web.whatsapp.com/send/"))

        # Collecting payment sets session WhatsApp payment confirmation URL
        pay_res = self.client.post(
            reverse("customers_collect_due", args=[self.customer.pk]),
            {"amount": "200.00", "payment_mode": "upi", "next": "statement"},
            follow=True,
        )
        self.assertEqual(pay_res.status_code, 200)
        self.assertContains(pay_res, "WhatsApp Payment Receipt")

    def test_template_crud_branch_and_tenant_isolation(self):
        self.client.force_login(self.owner)
        # Create custom template
        save_res = self.client.post(
            reverse("doc_template_manage"),
            data=json.dumps({
                "store_id": self.main_store.pk,
                "action": "save",
                "doc_type": "quotation",
                "name": "Wedding Estimate",
                "config": {"validity_days": 30, "prefix": "WED-", "footer_notes": "Advance 50%"},
                "is_default": True,
            }),
            content_type="application/json",
        )
        self.assertEqual(save_res.status_code, 200)
        tpl_id = save_res.json()["templates"][0]["id"]

        # Duplicate & Rename
        dup_res = self.client.post(
            reverse("doc_template_manage"),
            data=json.dumps({"store_id": self.main_store.pk, "action": "duplicate", "doc_type": "quotation", "template_id": tpl_id}),
            content_type="application/json",
        )
        self.assertEqual(dup_res.status_code, 200)
        self.assertEqual(len(dup_res.json()["templates"]), 2)

        # Other shop cannot touch or delete this template or use store_id
        self.client.force_login(self.other_owner)
        cross_del = self.client.post(
            reverse("doc_template_manage"),
            data=json.dumps({"store_id": self.other_store.pk, "action": "delete", "doc_type": "quotation", "template_id": tpl_id}),
            content_type="application/json",
        )
        self.assertEqual(cross_del.status_code, 404)
        self.assertTrue(DocumentTemplate.objects.filter(pk=tpl_id).exists())

        # Branch isolation: Rajkot manager editing Rajkot store does not leak into Main branch
        self.client.force_login(self.branch_mgr)
        self.client.post(
            reverse("doc_custom_save"),
            data=json.dumps({
                "store_id": self.branch_store.pk,
                "section": "quotation",
                "config": {"prefix": "RJT-QT-", "validity_days": 14},
            }),
            content_type="application/json",
        )
        rjt_eff = get_effective_doc_config(self.shop, self.branch_store)
        main_eff = get_effective_doc_config(self.shop, self.main_store)
        self.assertEqual(rjt_eff["quotation"]["prefix"], "RJT-QT-")
        self.assertNotEqual(main_eff["quotation"]["prefix"], "RJT-QT-")

    def test_logo_upload_validation_and_reset(self):
        self.client.force_login(self.owner)
        bad_file = SimpleUploadedFile("virus.txt", b"not an image", content_type="text/plain")
        r_bad = self.client.post(
            reverse("doc_custom_save"),
            {"section": "branding", "store_id": self.main_store.pk, "payload": "{}", "custom_logo": bad_file},
        )
        self.assertEqual(r_bad.status_code, 400)

        # Minimal valid 1x1 PNG bytes
        png_bytes = (
            b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
            b"\x08\x06\x00\x00\x00\x1f\x15c4\x00\x00\x00\nIDATx\x9cc`\x00\x00\x00\x02\x00\x01"
            b"\xe2!\xbc3\x00\x00\x00\x00IEND\xaeB`\x82"
        )
        good_file = SimpleUploadedFile("logo.png", png_bytes, content_type="image/png")
        r_ok = self.client.post(
            reverse("doc_custom_save"),
            {
                "section": "branding",
                "store_id": self.main_store.pk,
                "payload": json.dumps({"primary_color": "#be123c", "font_family": "Georgia, serif"}),
                "custom_logo": good_file,
            },
        )
        self.assertEqual(r_ok.status_code, 200)
        eff = get_effective_doc_config(self.shop, self.main_store)
        self.assertEqual(eff["branding"]["primary_color"], "#be123c")
        self.assertTrue(bool(eff["identity"]["logo_url"]))

        # Reset branding + receipt restores defaults
        rst = self.client.post(
            reverse("doc_custom_reset"),
            data=json.dumps({"store_id": self.main_store.pk, "section": "all"}),
            content_type="application/json",
        )
        self.assertEqual(rst.status_code, 200)
        eff_reset = get_effective_doc_config(self.shop, self.main_store)
        self.assertEqual(eff_reset["branding"]["primary_color"], "#4f46e5")

    def test_branch_switch_auto_updates_receipt_invoice_and_pos(self):
        self.branch_store.phone = "9033105901"
        self.branch_store.address = "Kalawad Road, Rajkot"
        self.branch_store.gst_no = "24RJTBR9999K1Z2"
        self.branch_store.save()

        self.main_store.phone = "9999900000"
        self.main_store.address = "MG Road, Junagadh"
        self.main_store.save()

        main_eff = get_effective_doc_config(self.shop, self.main_store)
        rjt_eff = get_effective_doc_config(self.shop, self.branch_store)
        self.assertEqual(main_eff["identity"]["phone"], "9999900000")
        self.assertEqual(rjt_eff["identity"]["business_name"], "Rajkot Branch")
        self.assertEqual(rjt_eff["identity"]["phone"], "9033105901")
        self.assertEqual(rjt_eff["identity"]["address"], "Kalawad Road, Rajkot")
        self.assertEqual(rjt_eff["identity"]["gstin"], "24RJTBR9999K1Z2")

        # Switching global active branch switches POS doc_custom and checkout receipt/invoice identity
        self.client.force_login(self.owner)
        sw = self.client.post(reverse("global_store_switch"), {"store_id": self.branch_store.pk})
        self.assertEqual(sw.status_code, 200)

        pos_res = self.client.get(reverse("pos"))
        self.assertEqual(pos_res.status_code, 200)
        pos_doc = json.loads(pos_res.context["doc_custom_json"])
        self.assertEqual(pos_doc["identity"]["business_name"], "Rajkot Branch")
        self.assertEqual(pos_doc["identity"]["phone"], "9033105901")

        # Updating Rajkot Branch phone via Store.save() automatically invalidates cache
        self.branch_store.phone = "9033105999"
        self.branch_store.save()
        rjt_after = get_effective_doc_config(self.shop, self.branch_store)
        self.assertEqual(rjt_after["identity"]["phone"], "9033105999")

        # Checkout on active branch stamps branch info onto sale detail & PDF
        StockMovement.objects.create(
            shop=self.shop, store=self.branch_store, product=self.product,
            qty=Decimal("5.00"), kind="opening",
        )
        ck = self.client.post(
            reverse("checkout"),
            data=json.dumps({
                "key": str(uuid.uuid4()),
                "items": [{"product": self.product.pk, "qty": 1}],
                "payments": [{"mode": "cash", "amount": 1180}],
            }),
            content_type="application/json",
        )
        self.assertEqual(ck.status_code, 200)
        data = ck.json()
        self.assertEqual(data["shop"]["name"], "Rajkot Branch")
        self.assertEqual(data["shop"]["phone"], "9033105999")
        detail = self.client.get(reverse("sale_detail", args=[data["id"]]))
        self.assertContains(detail, "Rajkot Branch")
        self.assertContains(detail, "Kalawad Road, Rajkot")
        pdf = self.client.get(reverse("sale_invoice_pdf", args=[data["id"]]))
        self.assertEqual(pdf.status_code, 200)
        self.assertEqual(pdf["Content-Type"], "application/pdf")

    def test_structured_whatsapp_builder_and_invoice_format(self):
        self.client.force_login(self.owner)
        # Save structured sales_bill (itemized thermal receipt style) with phone/website/footer lines
        res = self.client.post(
            reverse("doc_whatsapp_save"),
            data=json.dumps({
                "store_id": self.main_store.pk,
                "action": "save",
                "mode": "structured",
                "category": "sales_bill",
                "title": "Sales Bill Message",
                "is_enabled": True,
                "trigger_mode": "manual",
                "store_name_override": "Artyflakes",
                "store_phone_override": "9033506816",
                "store_website_override": "www.Artyflakes.com",
                "builder": {
                    "closing_text": "Thank you! Visit again.",
                    "show_payment_summary": True,
                    "show_website": True,
                    "show_invoice_link": False,
                    "show_customer_name": False,
                    "extra_details": [
                        {"label": "", "value": "Artyflakes Brand"},
                        {"label": "Manage By", "value": "<script>x()</script>Hitesh Sales"},
                    ],
                },
            }),
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 200)

        # Complete POS sale and verify rendered WhatsApp bill matches itemized receipt format
        ck = self.client.post(
            reverse("checkout"),
            data=json.dumps({
                "key": str(uuid.uuid4()),
                "items": [{"product": self.product.pk, "qty": 1, "line_discount": "180.00"}],
                "payments": [{"mode": "cash", "amount": "1500.00"}],
                "customer": self.customer.pk,
            }),
            content_type="application/json",
        )
        self.assertEqual(ck.status_code, 200)
        wa_text = ck.json()["whatsapp_text"]
        self.assertIn("Artyflakes", wa_text)
        self.assertIn("Phone: 9033506816", wa_text)
        self.assertIn("www.Artyflakes.com", wa_text)
        self.assertIn("Receipt No.:", wa_text)
        self.assertIn("Date & Time:", wa_text)
        self.assertIn("User: doc_owner", wa_text)
        self.assertIn("Clear Epoxy 1L", wa_text)
        self.assertIn("1x ₹1180.00", wa_text)
        self.assertIn("Items count: 1", wa_text)
        self.assertIn("Subtotal: ₹1000.00", wa_text)
        self.assertIn("TOTAL: ₹1000.00", wa_text)
        self.assertIn("Paid amount: ₹1500.00", wa_text)
        self.assertIn("Change: ₹500.00", wa_text)
        self.assertIn("Thank you! Visit again.", wa_text)
        self.assertIn("Artyflakes Brand", wa_text)
        self.assertIn("Manage By: Hitesh Sales", wa_text)
        self.assertNotIn("<script>", wa_text)

        # Sale detail page WhatsApp Invoice keeps GST invoice & PDF link format
        detail = self.client.get(reverse("sale_detail", args=[ck.json()["id"]]))
        self.assertEqual(detail.status_code, 200)
        inv_text = detail.context["whatsapp_invoice_text"]
        self.assertIn("🧾 INVOICE DETAILS", inv_text)
        self.assertIn("💳 PAYMENT SUMMARY", inv_text)
        self.assertIn("View / Download Invoice", inv_text)

        # Direct Meta Cloud API send works silently without opening a WhatsApp browser page
        from .models import ShopSettings
        sc = ShopSettings.for_shop(self.shop)
        sc.wa_delivery_mode = "cloud_api"
        sc.wa_cloud_phone_id = "1234567890"
        sc.wa_cloud_access_token = "EAAB_test_token"
        sc.save()

        class _FakeResp:
            def __enter__(self): return self
            def __exit__(self, *a): pass
            def read(self): return b'{"messages":[{"id":"wamid.test123"}]}'

        with patch("urllib.request.urlopen", return_value=_FakeResp()) as m_open:
            api_res = self.client.post(
                reverse("sale_whatsapp_send", args=[ck.json()["id"]]),
                data=json.dumps({"phone": "9033105901", "kind": "bill"}),
                content_type="application/json",
            )
            self.assertEqual(api_res.status_code, 200)
            self.assertTrue(api_res.json()["sent"])
            self.assertEqual(api_res.json()["message_id"], "wamid.test123")
            m_open.assert_called_once()
