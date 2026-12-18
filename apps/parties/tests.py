from django.test import TestCase
from django.urls import reverse

from apps.accounts.models import User
from apps.tenants.models import Shop
from .models import Customer, Supplier


class PartyTests(TestCase):
    def setUp(self):
        self.shop = Shop.objects.create(name="Artyflakes")
        self.other_shop = Shop.objects.create(name="Other")
        self.user = User.objects.create_user(
            username="owner", password="Password123!", shop=self.shop, role=User.Role.OWNER
        )
        self.client.force_login(self.user)

    def test_code_autogenerates_sequentially_per_shop(self):
        c1 = Customer.objects.create(shop=self.shop, name="Asha")
        c2 = Customer.objects.create(shop=self.shop, name="Bharat")
        s1 = Supplier.objects.create(shop=self.shop, name="Resin Co")
        c_other = Customer.objects.create(shop=self.other_shop, name="Other Cust")

        self.assertEqual(c1.code, "CS-00001")
        self.assertEqual(c2.code, "CS-00002")
        self.assertEqual(s1.code, "SP-00001")
        self.assertEqual(c_other.code, "CS-00001")

    def test_customer_create_with_all_fields_and_duplicate_code_rejected(self):
        payload = {
            "name": "Meera Arts",
            "code": "",
            "phone": "9876543210",
            "email": "meera@example.com",
            "tax_number": "24ABCDE1234F1Z5",
            "address": "12 MG Road",
            "shipping_address": "Warehouse 4",
            "city": "Ahmedabad",
            "country": "India",
            "notes": "VIP buyer",
            "is_active": "on",
        }
        res = self.client.post(reverse("customers_add"), payload)
        self.assertRedirects(res, reverse("customers"))

        customer = Customer.objects.get(shop=self.shop, name="Meera Arts")
        self.assertEqual(customer.code, "CS-00001")
        self.assertEqual(customer.tax_number, "24ABCDE1234F1Z5")
        self.assertEqual(customer.shipping_address, "Warehouse 4")
        self.assertEqual(customer.city, "Ahmedabad")
        self.assertEqual(customer.country, "India")
        self.assertEqual(customer.notes, "VIP buyer")
        self.assertTrue(customer.is_active)

        dup = self.client.post(reverse("customers_add"), {**payload, "name": "Second", "code": "CS-00001"})
        self.assertEqual(dup.status_code, 200)
        self.assertContains(dup, "This code is already in use.")

    def test_customer_list_and_form_render_fields(self):
        Customer.objects.create(shop=self.shop, name="Kiran", phone="9999999999", city="Surat")
        list_res = self.client.get(reverse("customers"))
        self.assertEqual(list_res.status_code, 200)
        self.assertContains(list_res, "CS-00001")
        self.assertContains(list_res, "Surat")
        self.assertContains(list_res, "Edit")

        form_res = self.client.get(reverse("customers_add"))
        self.assertEqual(form_res.status_code, 200)
        for label in ("Tax number (GSTIN)", "Shipping address", "Country", "Is active", "Generate"):
            self.assertContains(form_res, label)

    def test_code_generate_endpoints_for_customer_and_supplier(self):
        Customer.objects.create(shop=self.shop, name="First")
        c_res = self.client.get(reverse("customers_code_generate"))
        self.assertEqual(c_res.status_code, 200)
        self.assertEqual(c_res.json()["code"], "CS-00002")

        s_res = self.client.get(reverse("suppliers_code_generate"))
        self.assertEqual(s_res.status_code, 200)
        self.assertEqual(s_res.json()["code"], "SP-00001")

        cashier = User.objects.create_user(
            username="cashier", password="Password123!", shop=self.shop, role=User.Role.CASHIER
        )
        self.client.force_login(cashier)
        self.assertEqual(self.client.get(reverse("customers_code_generate")).status_code, 200)
        self.assertEqual(self.client.get(reverse("suppliers_code_generate")).status_code, 403)

    def test_fifo_due_collection_cash_shift_sync_and_loyalty_adjustment(self):
        import uuid
        from decimal import Decimal
        from apps.cash.models import CashMovement
        from apps.cash.services import calculate_shift_summary, open_shift
        from apps.catalog.models import Product, StockMovement
        from apps.reports.services import rpt_collected_credit
        from apps.sales.services import create_sale
        from apps.settings_app.models import StoreSettings
        from apps.tenants.models import Store

        store = Store.for_shop(self.shop)
        cfg = StoreSettings.for_store(store)
        cfg.enable_customer_credit = True
        cfg.pay_credit = True
        cfg.save()

        prod = Product.objects.create(shop=self.shop, name="Item", sku="IT1", sell_price=Decimal("100.00"), gst_rate=0)
        StockMovement.objects.create(shop=self.shop, product=prod, qty=20, kind="opening")
        cust = Customer.objects.create(shop=self.shop, name="Mohan", phone="9876543211")
        shift = open_shift(self.shop, store, self.user, opening_float=Decimal("500.00"))

        s1 = create_sale(self.shop, self.user, {
            "key": str(uuid.uuid4()),
            "customer": cust.pk,
            "items": [{"product": prod.pk, "qty": 2}],
            "payments": [{"mode": "credit", "amount": "200.00"}],
        }, store=store)
        s2 = create_sale(self.shop, self.user, {
            "key": str(uuid.uuid4()),
            "customer": cust.pk,
            "items": [{"product": prod.pk, "qty": 1}],
            "payments": [{"mode": "credit", "amount": "100.00"}],
        }, store=store)

        due_page = self.client.get(reverse("customers_due"))
        self.assertEqual(due_page.status_code, 200)
        self.assertContains(due_page, "Mohan")
        self.assertContains(due_page, "300.00")

        # Collect ₹250 in cash -> FIFO settles s1 completely (200) and s2 partially (50)
        collect_res = self.client.post(
            reverse("customers_collect_due", args=[cust.pk]),
            {"amount": "250.00", "payment_mode": "cash", "note": "Part settlement"},
            follow=True,
        )
        self.assertEqual(collect_res.status_code, 200)
        self.assertContains(collect_res, "Remaining due: ₹50.00")

        s1.refresh_from_db()
        s2.refresh_from_db()
        cust.refresh_from_db()
        self.assertEqual(s1.due_amount, Decimal("0.00"))
        self.assertEqual(s1.paid_amount, Decimal("200.00"))
        self.assertEqual(s2.due_amount, Decimal("50.00"))
        self.assertEqual(s2.paid_amount, Decimal("50.00"))
        self.assertEqual(cust.credit_balance, Decimal("50.00"))

        # Cash collection synced into active shift as credit_receipt
        cm = CashMovement.objects.get(shift=shift, movement_type="credit_receipt")
        self.assertEqual(cm.amount, Decimal("250.00"))
        summary = calculate_shift_summary(shift)
        self.assertEqual(summary["expected_cash"], Decimal("750.00"))

        # Report reflects collected credit payment
        rpt = rpt_collected_credit(self.shop, None, None)
        self.assertEqual(len(rpt["rows"]), 1)
        self.assertEqual(rpt["rows"][0][2], "Mohan")

        # Manual loyalty adjustment allowed for Owner, forbidden for Cashier
        loy_res = self.client.post(
            reverse("customers_adjust_loyalty", args=[cust.pk]),
            {"delta": "40", "note": "Welcome bonus"},
            follow=True,
        )
        self.assertEqual(loy_res.status_code, 200)
        cust.refresh_from_db()
        self.assertEqual(cust.loyalty_points, 40)

        cashier = User.objects.create_user("cashier2", password="Password123!", shop=self.shop, role=User.Role.CASHIER)
        self.client.force_login(cashier)
        self.assertEqual(
            self.client.post(reverse("customers_adjust_loyalty", args=[cust.pk]), {"delta": "10"}).status_code,
            403,
        )

        # Cross-tenant isolation
        other_user = User.objects.create_user("other_u", password="Password123!", shop=self.other_shop, role=User.Role.OWNER)
        self.client.force_login(other_user)
        self.assertEqual(self.client.get(reverse("customers_statement", args=[cust.pk])).status_code, 404)
        self.assertEqual(
            self.client.post(reverse("customers_collect_due", args=[cust.pk]), {"amount": "10"}).status_code,
            404,
        )
