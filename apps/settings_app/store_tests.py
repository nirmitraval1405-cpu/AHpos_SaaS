import json
import uuid
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse

from apps.accounts.models import User
from apps.catalog.models import Product, StockMovement
from apps.sales.models import Sale
from apps.sales.services import SaleError, create_sale
from apps.tenants.models import Shop, Store
from .models import ShopSubscription, StoreSettings, SubscriptionPlan


class StoreSettingsTests(TestCase):
    def setUp(self):
        cache.clear()
        self.shop = Shop.objects.create(name="ABC Retail", email="abc@example.com")
        self.other_shop = Shop.objects.create(name="Other Retail")
        self.owner = User.objects.create_user(
            username="owner", password="Password123!", shop=self.shop, role=User.Role.OWNER
        )
        self.cashier = User.objects.create_user(
            username="cashier", password="Password123!", shop=self.shop, role=User.Role.CASHIER
        )
        self.other_owner = User.objects.create_user(
            username="other_owner", password="Password123!", shop=self.other_shop, role=User.Role.OWNER
        )
        self.store = Store.for_shop(self.shop)
        self.other_store = Store.for_shop(self.other_shop)

    def test_store_info_update_logo_upload_and_permissions(self):
        # Cashier blocked
        self.client.force_login(self.cashier)
        self.assertEqual(self.client.get(reverse("store_settings")).status_code, 403)
        self.assertEqual(
            self.client.post(reverse("store_save_section", args=["info"]), {"store_id": self.store.pk}).status_code,
            403,
        )

        # Cross-tenant blocked (404)
        self.client.force_login(self.other_owner)
        self.assertEqual(self.client.get(reverse("store_settings") + f"?store={self.store.pk}").status_code, 404)
        self.assertEqual(
            self.client.post(reverse("store_save_section", args=["info"]), {"store_id": self.store.pk, "name": "Hacked"}).status_code,
            404,
        )

        # Owner updates info & uploads logo
        self.client.force_login(self.owner)
        logo = SimpleUploadedFile("logo.png", b"\x89PNG\r\n\x1a\n", content_type="image/png")
        res = self.client.post(reverse("store_save_section", args=["info"]), {
            "store_id": self.store.pk,
            "name": "Main Branch HQ",
            "code": "HQ",
            "city": "Ahmedabad",
            "state": "Gujarat",
            "country": "India",
            "pin_code": "380001",
            "gst_no": "24ABCDE1234F1Z5",
            "logo": logo,
        })
        self.assertEqual(res.status_code, 200)
        self.store.refresh_from_db()
        self.assertEqual(self.store.name, "Main Branch HQ")
        self.assertEqual(self.store.city, "Ahmedabad")
        self.assertTrue(bool(self.store.logo))

    def test_gst_invoice_payment_and_inventory_settings_affect_pos(self):
        self.client.force_login(self.owner)
        # Exclusive GST + custom invoice prefix + allow negative stock + disable UPI
        self.client.post(reverse("store_save_section", args=["tax"]), {
            "store_id": self.store.pk,
            "gst_enabled": "on",
            "gst_registration_type": "regular",
            "tax_calc_mode": "exclusive",
            "tax_scope": "intra",
            "default_gst_rate": "18.00",
            "cgst_rate": "9.00",
            "sgst_rate": "9.00",
            "igst_rate": "18.00",
            "utgst_rate": "9.00",
            "product_level_tax": "on",
        })
        self.client.post(reverse("store_save_section", args=["invoice"]), {
            "store_id": self.store.pk,
            "invoice_prefix": "AHM",
            "invoice_format": "{prefix}-{num}",
            "auto_invoice_numbering": "on",
            "invoice_starting_no": "10",
            "invoice_footer": "Visit again",
            "inv_show_gstin": "on",
        })
        self.client.post(reverse("store_save_section", args=["payments"]), {
            "store_id": self.store.pk,
            "pay_cash": "on",
            "default_payment_method": "cash",
        })
        self.client.post(reverse("store_save_section", args=["inventory"]), {
            "store_id": self.store.pk,
            "stock_management_enabled": "on",
            "allow_negative_stock": "on",
            "low_stock_threshold": "5",
            "default_stock_unit": "pcs",
            "default_barcode_type": "ean8",
            "stock_valuation_method": "fifo",
        })

        # Barcode generator honors EAN-8
        bc_res = self.client.get(reverse("barcode_generate"))
        self.assertEqual(len(bc_res.json()["barcode"]), 8)

        prod = Product.objects.create(shop=self.shop, name="Resin", sku="R1", sell_price="100.00", gst_rate="18.00")
        StockMovement.objects.create(shop=self.shop, product=prod, qty=1, kind="opening")

        # UPI disabled -> SaleError
        with self.assertRaises(SaleError):
            create_sale(self.shop, self.owner, {
                "key": str(uuid.uuid4()),
                "items": [{"product": prod.pk, "qty": 1}],
                "payments": [{"mode": "upi", "amount": "118.00"}],
            }, store=self.store)

        # Overselling qty=3 allowed because allow_negative_stock=True; exclusive GST adds 18% -> 354.00; invoice starts at AHM-0010
        sale = create_sale(self.shop, self.owner, {
            "key": str(uuid.uuid4()),
            "items": [{"product": prod.pk, "qty": 3}],
            "payments": [{"mode": "cash", "amount": "354.00"}],
        }, store=self.store)
        self.assertEqual(sale.invoice_no, "AHM-0010")
        self.assertEqual(str(sale.tax), "54.00")
        self.assertEqual(str(sale.total), "354.00")

        # Receipt config & preview render cleanly
        rcpt_res = self.client.post(reverse("store_save_section", args=["receipt"]), {
            "store_id": self.store.pk,
            "receipt_width": "58mm",
            "rcpt_show_name": "on",
            "rcpt_show_barcode": "on",
            "receipt_thank_you": "Custom Thanks!",
        })
        self.assertEqual(rcpt_res.status_code, 200)
        detail = self.client.get(reverse("sale_detail", args=[sale.pk]))
        self.assertContains(detail, "Custom Thanks!")
        self.assertContains(detail, "max-w-[220px]")

    def test_multi_store_switching_and_subscription_entitlements(self):
        self.client.force_login(self.owner)
        # Starter plan cannot create second store or save advanced customization
        self.assertEqual(
            self.client.post(reverse("store_create"), {"name": "Branch 2", "code": "B2"}).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(reverse("store_save_section", args=["customization"]), {
                "store_id": self.store.pk, "pos_theme": "dark", "primary_color": "#000000", "secondary_color": "#111111",
                "default_pos_layout": "keypad", "default_product_view": "list",
            }).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(reverse("store_save_section", args=["inventory"]), {
                "store_id": self.store.pk, "stock_management_enabled": "on", "enable_batch_tracking": "on",
                "low_stock_threshold": "5", "default_stock_unit": "pcs", "default_barcode_type": "ean13",
                "stock_valuation_method": "fifo",
            }).status_code,
            403,
        )

        # Upgrade to Pro plan -> multi-store & customization enabled
        SubscriptionPlan.ensure_defaults()
        pro = SubscriptionPlan.objects.get(code="pro")
        sub = ShopSubscription.for_shop(self.shop)
        sub.plan = pro
        sub.save()

        create_res = self.client.post(reverse("store_create"), {"name": "Rajkot Branch", "code": "RJT", "city": "Rajkot"})
        self.assertEqual(create_res.status_code, 200)
        branch2_id = create_res.json()["store_id"]

        # Settings remain isolated between store 1 and branch 2
        self.client.post(reverse("store_save_section", args=["invoice"]), {
            "store_id": branch2_id,
            "invoice_prefix": "RJT",
            "invoice_format": "{prefix}/{fy}/{num}",
            "auto_invoice_numbering": "on",
            "invoice_starting_no": "1",
        })
        self.assertEqual(StoreSettings.for_store(self.store).invoice_prefix, "INV")
        self.assertEqual(StoreSettings.for_store(Store.objects.get(pk=branch2_id)).invoice_prefix, "RJT")

        # Switching stores updates session & UI
        sw = self.client.get(reverse("store_settings") + f"?store={branch2_id}")
        self.assertEqual(sw.status_code, 200)
        self.assertContains(sw, "Rajkot Branch")
        self.assertContains(sw, "Branch Management")

        # Dedicated Branch Management page lists branches and creation option
        branches_page = self.client.get(reverse("store_branches"))
        self.assertEqual(branches_page.status_code, 200)
        self.assertContains(branches_page, "Rajkot Branch")
        self.assertContains(branches_page, "+ Create Branch")
