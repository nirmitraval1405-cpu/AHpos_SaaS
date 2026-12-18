import uuid
from datetime import date
from django.test import TestCase
from django.urls import reverse

from apps.accounts.models import User
from apps.catalog.models import Category, Product, StockMovement
from apps.parties.models import Customer, Supplier
from apps.purchases.models import Purchase, PurchaseItem
from apps.sales.services import create_sale, void_sale
from apps.tenants.models import Shop
from .services import REPORTS_BY_SLUG


class ReportTests(TestCase):
    def setUp(self):
        self.shop = Shop.objects.create(name="Artyflakes")
        self.other_shop = Shop.objects.create(name="Secret Shop")
        self.owner = User.objects.create_user(
            username="owner", password="Password123!", shop=self.shop, role=User.Role.OWNER
        )
        self.cashier = User.objects.create_user(
            username="cashier", password="Password123!", shop=self.shop, role=User.Role.CASHIER
        )

        cat = Category.objects.create(shop=self.shop, name="Resin")
        self.prod = Product.objects.create(
            shop=self.shop, category=cat, name="Clear Resin", sku="CR-1",
            barcode="89010001", mrp="150.00", cost_price="60.00", sell_price="118.00",
            gst_rate="18.00", reorder_level=5,
        )
        StockMovement.objects.create(shop=self.shop, product=self.prod, qty=10, kind="opening")
        StockMovement.objects.create(shop=self.shop, product=self.prod, qty=-2, kind="adjustment", note="Damaged bottle")

        self.customer = Customer.objects.create(shop=self.shop, name="Riya", phone="9876543210")
        self.supplier = Supplier.objects.create(shop=self.shop, name="Resin Supply")

        purchase = Purchase.objects.create(
            shop=self.shop, supplier=self.supplier, bill_no="PB-101", date=date.today(), total="120.00"
        )
        PurchaseItem.objects.create(purchase=purchase, product=self.prod, qty=2, cost_price="60.00")

        # Active sale with bill discount & item price override
        create_sale(
            self.shop,
            self.owner,
            {
                "key": str(uuid.uuid4()),
                "customer": self.customer.pk,
                "discount": "10.00",
                "items": [{"product": self.prod.pk, "qty": 4, "price": "100.00"}],
                "payments": [{"mode": "cash", "amount": "390.00"}],
            },
        )
        # Voided sale for void/return reports
        voided = create_sale(
            self.shop,
            self.owner,
            {
                "key": str(uuid.uuid4()),
                "items": [{"product": self.prod.pk, "qty": 1}],
                "payments": [{"mode": "upi", "amount": "118.00"}],
            },
        )
        void_sale(self.shop, voided.pk)

        # Other shop data must not leak
        other_prod = Product.objects.create(
            shop=self.other_shop, name="Other Secret Product", sku="OTH-1", sell_price="999.00"
        )
        StockMovement.objects.create(shop=self.other_shop, product=other_prod, qty=5, kind="opening")

    def test_cashier_cannot_access_reports(self):
        self.client.force_login(self.cashier)
        self.assertEqual(self.client.get(reverse("reports")).status_code, 403)
        self.assertEqual(self.client.get(reverse("report_detail", args=["daily-sales"])).status_code, 403)

    def test_index_and_all_31_reports_render_cleanly_with_shop_isolation(self):
        self.client.force_login(self.owner)
        idx = self.client.get(reverse("reports"))
        self.assertEqual(idx.status_code, 200)
        self.assertEqual(len(REPORTS_BY_SLUG), 31)

        for slug in REPORTS_BY_SLUG:
            res = self.client.get(reverse("report_detail", args=[slug]))
            self.assertEqual(res.status_code, 200, f"Report {slug} failed")
            self.assertNotContains(res, "Other Secret Product")

        self.assertEqual(self.client.get(reverse("report_detail", args=["unknown-slug"])).status_code, 404)

    def test_csv_export_and_profit_loss_values(self):
        self.client.force_login(self.owner)
        csv_res = self.client.get(reverse("report_detail", args=["sales-by-product"]) + "?export=csv")
        self.assertEqual(csv_res.status_code, 200)
        self.assertEqual(csv_res["Content-Type"], "text/csv; charset=utf-8")
        self.assertIn("Clear Resin", csv_res.content.decode())

        pnl = self.client.get(reverse("report_detail", args=["profit-and-loss"]))
        self.assertEqual(pnl.status_code, 200)
        # 4 * 60 cost = 240.00 COGS
        self.assertContains(pnl, "₹240.00")
