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


class ContextProcessorOptimizationTests(TestCase):
    def setUp(self):
        from django.core.cache import cache
        from apps.settings_app.models import ShopSettings, ShopSubscription, SubscriptionPlan
        from apps.tenants.models import Store

        cache.clear()
        SubscriptionPlan.ensure_defaults()
        self.shop_a = Shop.objects.create(name="Shop Alpha")
        self.store_a1 = Store.for_shop(self.shop_a)
        self.store_a2 = Store.objects.create(shop=self.shop_a, name="Alpha Branch 2", code="AB2", is_main=False)
        self.shop_b = Shop.objects.create(name="Shop Beta")
        self.store_b1 = Store.for_shop(self.shop_b)

        self.owner_a = User.objects.create_user(
            username="owner_a", password="Password123!", shop=self.shop_a, role=User.Role.OWNER
        )
        self.owner_b = User.objects.create_user(
            username="owner_b", password="Password123!", shop=self.shop_b, role=User.Role.OWNER
        )

        ShopSubscription.for_shop(self.shop_a)
        ShopSubscription.for_shop(self.shop_b)

        for shop in (self.shop_a, self.shop_b):
            ss = ShopSettings.for_shop(shop)
            ss.notify_in_app = True
            ss.notify_low_stock = True
            ss.notify_new_order = True
            ss.notify_subscription = True
            ss.save()

        self.prod_a = Product.objects.create(
            shop=self.shop_a, store=self.store_a1, name="Alpha Resin", sku="AL-1",
            barcode="89010010", sell_price="100.00", reorder_level=5,
        )
        StockMovement.objects.create(shop=self.shop_a, store=self.store_a1, product=self.prod_a, qty=2, kind="opening")

        self.prod_b = Product.objects.create(
            shop=self.shop_b, store=self.store_b1, name="Beta Paint", sku="BT-1",
            barcode="89020020", sell_price="200.00", reorder_level=5,
        )
        StockMovement.objects.create(shop=self.shop_b, store=self.store_b1, product=self.prod_b, qty=20, kind="opening")

    def test_plan_catalog_caching_and_invalidation(self):
        from django.core.cache import cache
        from apps.settings_app.models import PLANS_CATALOG_CACHE_KEY, ShopSubscription, SubscriptionPlan

        cache.delete(PLANS_CATALOG_CACHE_KEY)
        # First read populates cache
        with self.assertNumQueries(1):
            plans = SubscriptionPlan.get_active_catalog()
        self.assertGreaterEqual(len(plans), 3)

        # Repeated catalog reads hit cache with 0 DB queries
        with self.assertNumQueries(0):
            cached_plans = SubscriptionPlan.get_active_catalog()
        self.assertEqual([p.code for p in cached_plans], [p.code for p in plans])

        # ShopSubscription.for_shop skips ensure_defaults on existing shops (1 query total)
        with self.assertNumQueries(1):
            sub = ShopSubscription.for_shop(self.shop_a)
        self.assertEqual(sub.shop_id, self.shop_a.pk)

        # Creating or updating a plan invalidates cache and reflects changes immediately
        enterprise = SubscriptionPlan.objects.create(
            code="enterprise",
            name="Enterprise",
            monthly_price="4999.00",
            yearly_price="49990.00",
            max_users=250,
            max_products=100000,
            max_stores=50,
            sort_order=4,
        )
        self.assertIsNone(cache.get(PLANS_CATALOG_CACHE_KEY))
        refreshed = SubscriptionPlan.get_active_catalog()
        self.assertIn("enterprise", [p.code for p in refreshed])

        enterprise.name = "Enterprise Plus"
        enterprise.save()
        self.assertIsNone(cache.get(PLANS_CATALOG_CACHE_KEY))
        self.assertIn("Enterprise Plus", [p.name for p in SubscriptionPlan.get_active_catalog()])

        enterprise.delete()
        self.assertNotIn("enterprise", [p.code for p in SubscriptionPlan.get_active_catalog()])

    def test_in_app_alerts_caching_tenant_branch_isolation_and_stock_invalidation(self):
        from django.core.cache import cache
        from apps.settings_app.models import ShopSettings
        from apps.settings_app.services import build_in_app_alerts

        ss_a = ShopSettings.for_shop(self.shop_a)
        ss_b = ShopSettings.for_shop(self.shop_b)

        # First call builds & caches Shop A Branch 1 alerts (contains Alpha Resin low stock)
        alerts_a1 = build_in_app_alerts(self.shop_a, ss_a, store=self.store_a1)
        self.assertTrue(any("Alpha Resin" in a["detail"] for a in alerts_a1))

        # Second call within 60s uses 0 DB queries
        with self.assertNumQueries(0):
            cached_a1 = build_in_app_alerts(self.shop_a, ss_a, store=self.store_a1)
        self.assertEqual(cached_a1, alerts_a1)

        # Different branch on Shop A has isolated alerts (store_a2 has no low stock products)
        alerts_a2 = build_in_app_alerts(self.shop_a, ss_a, store=self.store_a2)
        self.assertEqual(alerts_a2, [])

        # Shop B alerts are completely isolated from Shop A
        alerts_b = build_in_app_alerts(self.shop_b, ss_b, store=self.store_b1)
        self.assertEqual(alerts_b, [])

        # Cache expiration triggers fresh recalculation
        cache.clear()
        alerts_after_expire = build_in_app_alerts(self.shop_a, ss_a, store=self.store_a1)
        self.assertTrue(any("Alpha Resin" in a["detail"] for a in alerts_after_expire))

        # Stock replenishment immediately invalidates alert accurately, and bulk writes do not thrash cache
        StockMovement.objects.create(shop=self.shop_a, store=self.store_a1, product=self.prod_a, qty=10, kind="purchase")
        StockMovement.objects.create(shop=self.shop_a, store=self.store_a1, product=self.prod_a, qty=1, kind="adjustment")
        alerts_replenished = build_in_app_alerts(self.shop_a, ss_a, store=self.store_a1)
        self.assertEqual(alerts_replenished, [])

    def test_routes_lightweight_htmx_and_full_html_context(self):
        self.client.force_login(self.owner_a)

        # Full HTML pages retain nav_items, alerts, and shop/store settings
        dash = self.client.get(reverse("dashboard"))
        self.assertEqual(dash.status_code, 200)
        self.assertTrue(len(dash.context["nav_items"]) > 0)
        self.assertTrue(any("Alpha Resin" in a["detail"] for a in dash.context["in_app_alerts"]))

        # Repeated dashboard hit executes 0 StockMovement/SubscriptionPlan queries via alert caching
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        with CaptureQueriesContext(connection) as ctx:
            dash2 = self.client.get(reverse("dashboard"))
        self.assertEqual(dash2.status_code, 200)
        sqls = [q["sql"] for q in ctx]
        self.assertFalse(any("settings_app_subscriptionplan" in s for s in sqls))

        # Targeted HTMX partial on /products/ returns partial fragment cleanly & skips nav context
        htmx_res = self.client.get(reverse("products") + "?q=Alpha", HTTP_HX_REQUEST="true")
        self.assertEqual(htmx_res.status_code, 200)
        self.assertContains(htmx_res, "Alpha Resin")
        self.assertNotIn("nav_items", htmx_res.context)

        # Boosted HTMX request still receives full navigation context
        boosted_res = self.client.get(reverse("products"), HTTP_HX_REQUEST="true", HTTP_HX_BOOSTED="true")
        self.assertEqual(boosted_res.status_code, 200)
        self.assertIn("nav_items", boosted_res.context)
        self.assertTrue(len(boosted_res.context["nav_items"]) > 0)

        # Lightweight POS lookup & Barcode SVG endpoints work cleanly with zero nav/plan queries
        with CaptureQueriesContext(connection) as lookup_ctx:
            lookup = self.client.get(reverse("pos_lookup") + "?q=Alpha")
        self.assertEqual(lookup.status_code, 200)
        self.assertEqual(len(lookup.json()["products"]), 1)
        self.assertFalse(any("settings_app_subscriptionplan" in q["sql"] for q in lookup_ctx))

        svg_res = self.client.get(reverse("label_barcode_svg") + "?code=89010010&type=code128")
        self.assertEqual(svg_res.status_code, 200)
        self.assertIn("<svg", svg_res.json()["svg"])

        barcode_page = self.client.get(reverse("product_barcode", args=[self.prod_a.pk]))
        self.assertEqual(barcode_page.status_code, 200)
        self.assertContains(barcode_page, "Alpha Resin")

    def test_platform_admin_root_redirects_and_403_template_renders(self):
        plat_admin = User.objects.create_superuser(
            username="plat_root", password="Password123!", email="plat@example.com",
            shop=None, role=User.Role.ADMIN, is_platform_operator=True,
        )
        self.client.force_login(plat_admin)
        root_res = self.client.get(reverse("dashboard"))
        self.assertRedirects(root_res, reverse("platform:overview"), fetch_redirect_response=False)

        # Visiting a store-only view without a shop shows the styled 403 page
        pos_res = self.client.get(reverse("pos"))
        self.assertEqual(pos_res.status_code, 403)
        self.assertContains(pos_res, "No shop linked to this account.", status_code=403)
        self.assertContains(pos_res, "Open Platform Admin", status_code=403)

    def test_cashier_dashboard_hides_store_financials(self):
        cashier = User.objects.create_user(
            username="priv_cashier", password="Password123!", shop=self.shop_a, store=self.store_a1, role=User.Role.CASHIER
        )
        create_sale(
            self.shop_a,
            self.owner_a,
            {
                "key": str(uuid.uuid4()),
                "items": [{"product": self.prod_a.pk, "qty": 1}],
                "payments": [{"mode": "cash", "amount": "100.00"}],
            },
            store=self.store_a1,
        )
        self.client.force_login(cashier)
        res = self.client.get(reverse("dashboard"))
        self.assertEqual(res.status_code, 200)
        self.assertFalse(res.context["can_view_financials"])
        self.assertNotContains(res, "Today's Sales")
        self.assertNotContains(res, "Sales Overview")
        self.assertNotContains(res, "Top Customers")
        self.assertContains(res, "Open POS")

