import uuid
from django.test import TestCase
from django.urls import reverse

from apps.accounts.models import User
from apps.catalog.models import Category, Product, StockMovement
from apps.parties.models import Customer
from apps.sales.services import create_sale
from apps.tenants.models import Shop


class DashboardTests(TestCase):
    def setUp(self):
        self.shop = Shop.objects.create(name="Artyflakes")
        self.other_shop = Shop.objects.create(name="Other")
        self.user = User.objects.create_user(
            username="owner", password="Password123!", shop=self.shop, role=User.Role.OWNER
        )
        self.cat_resin = Category.objects.create(shop=self.shop, name="Resin")
        self.cat_mould = Category.objects.create(shop=self.shop, name="Moulds")
        self.product = Product.objects.create(
            shop=self.shop, category=self.cat_resin, name="Crystal Clear Resin", sku="CR-1001", sell_price="1100.00", reorder_level=5
        )
        self.product2 = Product.objects.create(
            shop=self.shop, category=self.cat_mould, name="Silicone Mould", sku="SM-101", sell_price="200.00", reorder_level=2
        )
        StockMovement.objects.create(shop=self.shop, product=self.product, qty=6, kind="opening")
        StockMovement.objects.create(shop=self.shop, product=self.product2, qty=10, kind="opening")
        self.customer = Customer.objects.create(shop=self.shop, name="Riya Sharma", phone="9876543210", is_active=True)

        # Unrelated shop data must not leak into this shop's dashboard
        other_prod = Product.objects.create(
            shop=self.other_shop, name="Secret Item", sku="SEC-1", sell_price="9999.00"
        )
        StockMovement.objects.create(shop=self.other_shop, product=other_prod, qty=5, kind="opening")
        other_user = User.objects.create_user(
            username="other", password="Password123!", shop=self.other_shop, role=User.Role.OWNER
        )
        other_cust = Customer.objects.create(shop=self.other_shop, name="Secret Buyer", is_active=True)
        create_sale(
            self.other_shop,
            other_user,
            {
                "key": str(uuid.uuid4()),
                "customer": other_cust.pk,
                "items": [{"product": other_prod.pk, "qty": 1}],
                "payments": [{"mode": "cash", "amount": "9999.00"}],
            },
        )

    def test_dashboard_renders_live_metrics_chart_and_top_products(self):
        create_sale(
            self.shop,
            self.user,
            {
                "key": str(uuid.uuid4()),
                "customer": self.customer.pk,
                "items": [
                    {"product": self.product.pk, "qty": 2},
                    {"product": self.product2.pk, "qty": 1},
                ],
                "payments": [{"mode": "cash", "amount": "2400.00"}],
            },
        )
        # Store Customization primary/secondary colors apply to Sales Overview & Category Pie chart
        from apps.settings_app.models import StoreSettings
        from apps.tenants.models import Store
        cfg = StoreSettings.for_store(Store.for_shop(self.shop))
        cfg.primary_color = "#16a34a"
        cfg.secondary_color = "#0f172a"
        cfg.save(update_fields=["primary_color", "secondary_color"])

        # Stock of self.product is now 4 <= reorder_level (5), so it appears in Low Stock Warning
        self.client.force_login(self.user)
        res = self.client.get(reverse("dashboard"))
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.context["range_mode"], "hours")
        self.assertEqual(len(res.context["chart"]["points"]), 24)
        self.assertContains(res, "#16a34a")
        self.assertContains(res, "#0f172a")
        self.assertContains(res, "₹2400.00")
        self.assertContains(res, "Sales Overview")
        self.assertContains(res, "Today (Hourly)")
        self.assertContains(res, "Sales by Category")
        self.assertContains(res, "Resin")
        self.assertContains(res, "Moulds")
        self.assertContains(res, "Top Selling Products")
        self.assertContains(res, "Crystal Clear Resin")
        self.assertContains(res, "Top Customers")
        self.assertContains(res, "Riya Sharma")
        self.assertContains(res, "Low Stock Warning")
        self.assertNotContains(res, "Secret Item")
        self.assertNotContains(res, "Secret Buyer")
        self.assertNotContains(res, "9999.00")

        res_7d = self.client.get(reverse("dashboard") + "?range=7")
        self.assertEqual(res_7d.status_code, 200)
        self.assertEqual(res_7d.context["range_days"], 7)

        res_30d = self.client.get(reverse("dashboard") + "?range=30")
        self.assertEqual(res_30d.status_code, 200)
        self.assertEqual(res_30d.context["range_days"], 30)

    def test_global_search_and_store_switcher_isolation(self):
        from apps.tenants.models import Store
        b2 = Store.objects.create(shop=self.shop, name="Satellite Branch", code="SAT")
        other_store = Store.objects.create(shop=self.other_shop, name="Secret Store", code="SEC")

        self.client.force_login(self.user)
        # Search matches shop product & customer, excludes other_shop
        sr = self.client.get(reverse("global_search") + "?q=Crystal")
        self.assertEqual(sr.status_code, 200)
        titles = [r["title"] for r in sr.json()["results"]]
        self.assertIn("Crystal Clear Resin", titles)
        self.assertNotIn("Secret Item", titles)

        sr_other = self.client.get(reverse("global_search") + "?q=Secret")
        self.assertEqual(sr_other.json()["results"], [])

        # Global branch switcher works within tenant and rejects cross-tenant store
        sw = self.client.post(reverse("global_store_switch"), {"store_id": b2.pk})
        self.assertEqual(sw.status_code, 200)
        self.assertEqual(self.client.session.get("active_store_id"), b2.pk)
        bad_sw = self.client.post(reverse("global_store_switch"), {"store_id": other_store.pk})
        self.assertEqual(bad_sw.status_code, 404)

    def test_branch_data_isolation_across_dashboard_products_pos_sales_and_reports(self):
        from apps.catalog.transfers import create_transfer_request, receive_transfer
        from apps.tenants.models import Store

        main = Store.for_shop(self.shop)
        rajkot = Store.objects.create(shop=self.shop, name="Rajkot Branch", code="RJT", is_main=False)
        self.client.force_login(self.user)

        # Create sale in Main Branch
        create_sale(
            self.shop,
            self.user,
            {
                "key": str(uuid.uuid4()),
                "customer": self.customer.pk,
                "items": [{"product": self.product.pk, "qty": 1}],
                "payments": [{"mode": "cash", "amount": "1100.00"}],
            },
            store=main,
        )

        # Switch to Rajkot Branch -> zero sales, zero main-branch products/customers
        self.client.post(reverse("global_store_switch"), {"store_id": rajkot.pk})
        dash_rjt = self.client.get(reverse("dashboard"))
        self.assertEqual(dash_rjt.status_code, 200)
        self.assertEqual(dash_rjt.context["today_sales"], "0.00")
        self.assertEqual(dash_rjt.context["today_orders"], 0)
        self.assertEqual(dash_rjt.context["low_stock_count"], 0)

        prods_rjt = self.client.get(reverse("products"))
        self.assertNotContains(prods_rjt, "Crystal Clear Resin")
        self.assertNotContains(prods_rjt, "Silicone Mould")

        sales_rjt = self.client.get(reverse("sales"))
        self.assertNotContains(sales_rjt, "1100.00")

        cust_rjt = self.client.get(reverse("customers"))
        self.assertNotContains(cust_rjt, "Riya Sharma")

        rpt_rjt = self.client.get(reverse("report_detail", args=["daily-sales"]))
        self.assertEqual(rpt_rjt.context["data"]["rows"], [])

        # Product added while in Rajkot Branch belongs only to Rajkot
        add_res = self.client.post(reverse("product_add"), {
            "name": "Rajkot Exclusive Paint",
            "sku": "RJT-01",
            "sell_price": "250.00",
            "cost_price": "150.00",
            "gst_rate": "0",
            "reorder_level": "2",
            "opening_stock": "8",
        })
        self.assertEqual(add_res.status_code, 302)
        self.assertContains(self.client.get(reverse("products")), "Rajkot Exclusive Paint")

        # Main branch does NOT see Rajkot product, sees its own ₹1100 sale
        self.client.post(reverse("global_store_switch"), {"store_id": main.pk})
        dash_main = self.client.get(reverse("dashboard"))
        self.assertEqual(dash_main.context["today_sales"], "1100.00")
        self.assertNotContains(self.client.get(reverse("products")), "Rajkot Exclusive Paint")

        # Transferring Main's product to Rajkot makes it appear in Rajkot with transferred stock
        trf = create_transfer_request(
            self.shop,
            self.user,
            from_store_id=main.pk,
            to_store_id=rajkot.pk,
            items=[{"product_id": self.product.pk, "qty": 2}],
            dispatch_now=True,
        )
        receive_transfer(self.shop, trf.pk, self.user)
        self.client.post(reverse("global_store_switch"), {"store_id": rajkot.pk})
        self.assertContains(self.client.get(reverse("products")), "Crystal Clear Resin")
