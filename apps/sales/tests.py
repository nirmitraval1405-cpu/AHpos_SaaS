import json
import uuid
from unittest.mock import patch
from django.core import mail
from django.test import TestCase
from django.urls import reverse

from apps.accounts.models import User
from apps.catalog.models import Product, StockMovement
from apps.parties.models import Customer
from apps.tenants.models import Shop
from .models import Payment, Sale
from .services import SaleError, create_sale, void_sale


class SaleTests(TestCase):
    def setUp(self):
        self.shop = Shop.objects.create(name="A")
        self.user = User.objects.create_user("a", password="x", shop=self.shop)
        self.pen = Product.objects.create(shop=self.shop, name="Pen", sku="P1",
                                          sell_price=118, gst_rate=18)
        StockMovement.objects.create(shop=self.shop, product=self.pen, qty=5, kind="opening")

    def bill(self, qty, amount):
        return {"key": str(uuid.uuid4()), "items": [{"product": self.pen.pk, "qty": qty}],
                "payments": [{"mode": "cash", "amount": amount}]}

    def stock(self):
        return Product.objects.with_stock().get(pk=self.pen.pk).stock

    def test_sale_double_click_and_void(self):
        data = self.bill(2, 236)
        sale = create_sale(self.shop, self.user, data)
        create_sale(self.shop, self.user, data)          # same click twice
        self.assertEqual(Sale.objects.count(), 1)
        self.assertEqual((sale.tax, self.stock()), (36, 3))
        void_sale(self.shop, sale.pk)
        self.assertEqual(self.stock(), 5)

    def test_pos_product_line_discount_persists_on_sale_and_item(self):
        self.client.force_login(self.user)
        res = self._post_checkout({
            "key": str(uuid.uuid4()),
            "items": [{"product": self.pen.pk, "qty": 2, "line_discount": "36.00"}],
            "discount": "0.00",
            "payments": [{"mode": "cash", "amount": "200.00"}],
        })
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertEqual(body["total"], "200.00")
        self.assertEqual(body["discount"], "36.00")
        sale = Sale.objects.get(pk=body["id"])
        self.assertEqual(str(sale.discount), "36.00")
        self.assertEqual(str(sale.items.first().discount_amount), "36.00")

    def test_cannot_oversell(self):
        with self.assertRaises(SaleError):
            create_sale(self.shop, self.user, self.bill(9, 1062))
        self.assertEqual(Sale.objects.count(), 0)

    def test_pos_allow_out_of_stock_checkout_succeeds_with_warning(self):
        self.client.force_login(self.user)
        payload = self.bill(9, 1062)
        payload["allow_out_of_stock"] = True
        res = self._post_checkout(payload)
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertEqual(self.stock(), -4)
        self.assertTrue(any("-4" in w for w in body["stock_warnings"]))

    def test_sale_detail_change_stock_warning_notes_and_email(self):
        customer = Customer.objects.create(
            shop=self.shop, name="Riya", phone="9876543210", email="riya@example.com"
        )
        data = self.bill(3, 354)
        data["customer"] = customer.pk
        sale = create_sale(self.shop, self.user, data)

        self.client.force_login(self.user)
        res = self.client.get(reverse("sale_detail", args=[sale.pk]) + "?change=146.00")
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "₹ 146.00")
        self.assertContains(res, "stock is now 2. Please check the count.")
        self.assertContains(res, "WhatsApp bill")
        self.assertContains(res, "https://web.whatsapp.com/send/?phone=919876543210")

        note_res = self.client.post(
            reverse("sale_note", args=[sale.pk]),
            {"note": "Deliver tomorrow", "change": "146.00"},
            follow=True,
        )
        self.assertEqual(note_res.status_code, 200)
        sale.refresh_from_db()
        self.assertEqual(sale.note, "Deliver tomorrow")
        self.assertContains(note_res, "Deliver tomorrow")
        self.assertContains(note_res, "₹ 146.00")

        email_res = self.client.post(
            reverse("sale_email", args=[sale.pk]),
            {"email": "riya@example.com"},
            follow=True,
        )
        self.assertEqual(email_res.status_code, 200)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn(sale.invoice_no, mail.outbox[0].subject)
        self.assertContains(email_res, "Receipt email sent successfully.")

    def _post_checkout(self, payload):
        return self.client.post(
            reverse("checkout"),
            data=json.dumps(payload),
            content_type="application/json",
        )

    def test_checkout_exact_excess_change_and_double_click_idempotency(self):
        self.client.force_login(self.user)
        # Excess cash payment (2 x 118 = 236, paid 500 -> change 264)
        key = str(uuid.uuid4())
        payload = {
            "key": key,
            "items": [{"product": self.pen.pk, "qty": 2}],
            "payments": [{"mode": "cash", "amount": "500.00"}],
        }
        res1 = self._post_checkout(payload)
        self.assertEqual(res1.status_code, 200)
        body1 = res1.json()
        self.assertEqual(body1["total"], "236.00")
        self.assertEqual(body1["amount_received"], "500.00")
        self.assertEqual(body1["change_returned"], "264.00")
        self.assertEqual(body1["tax"], "36.00")
        self.assertEqual(self.stock(), 3)
        self.assertEqual(Payment.objects.get(sale_id=body1["id"]).amount, 236)

        # Double-click with same key does not create duplicate or deduct stock twice
        res2 = self._post_checkout(payload)
        self.assertEqual(res2.status_code, 200)
        self.assertEqual(res2.json()["id"], body1["id"])
        self.assertEqual(res2.json()["change_returned"], "264.00")
        self.assertEqual(Sale.objects.count(), 1)
        self.assertEqual(self.stock(), 3)

        # Fallback detail page remains accessible
        detail_res = self.client.get(body1["detail_url"])
        self.assertEqual(detail_res.status_code, 200)
        self.assertContains(detail_res, "₹ 264.00")

        # Immediate second sale with new key & exact payment (0 change)
        res3 = self._post_checkout({
            "key": str(uuid.uuid4()),
            "items": [{"product": self.pen.pk, "qty": 1}],
            "payments": [{"mode": "cash", "amount": "118.00"}],
        })
        self.assertEqual(res3.status_code, 200)
        self.assertEqual(res3.json()["change_returned"], "0.00")
        self.assertEqual(Sale.objects.count(), 2)
        self.assertEqual(self.stock(), 2)

    def test_checkout_multiple_products_discount_gst_and_customer(self):
        notebook = Product.objects.create(
            shop=self.shop, name="Notebook", sku="N1", barcode="8900001",
            sell_price=200, gst_rate=0,
        )
        StockMovement.objects.create(shop=self.shop, product=notebook, qty=10, kind="opening")
        customer = Customer.objects.create(shop=self.shop, name="Arjun", phone="9998887776")

        self.client.force_login(self.user)
        res = self._post_checkout({
            "key": str(uuid.uuid4()),
            "customer": customer.pk,
            "discount": 18,
            "items": [
                {"product": self.pen.pk, "qty": 1},
                {"product": notebook.pk, "qty": 2},
            ],
            "payments": [{"mode": "cash", "amount": "600.00"}],
        })
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertEqual(body["customer"]["name"], "Arjun")
        self.assertEqual(len(body["items"]), 2)
        self.assertEqual(body["subtotal"], "518.00")
        self.assertEqual(body["discount"], "18.00")
        self.assertEqual(body["total"], "500.00")
        self.assertEqual(body["amount_received"], "600.00")
        self.assertEqual(body["change_returned"], "100.00")

    def test_checkout_validation_and_error_handling(self):
        self.client.force_login(self.user)

        # Partial / underpayment rejected
        short = self._post_checkout({
            "key": str(uuid.uuid4()),
            "items": [{"product": self.pen.pk, "qty": 1}],
            "payments": [{"mode": "cash", "amount": "50.00"}],
        })
        self.assertEqual(short.status_code, 400)
        self.assertIn("Payments must add up to", short.json()["error"])

        # Excess non-cash payment rejected
        over_card = self._post_checkout({
            "key": str(uuid.uuid4()),
            "items": [{"product": self.pen.pk, "qty": 1}],
            "payments": [{"mode": "card", "amount": "200.00"}],
        })
        self.assertEqual(over_card.status_code, 400)

        # Insufficient stock rejected
        no_stock = self._post_checkout({
            "key": str(uuid.uuid4()),
            "items": [{"product": self.pen.pk, "qty": 9}],
            "payments": [{"mode": "cash", "amount": "1500.00"}],
        })
        self.assertEqual(no_stock.status_code, 400)
        self.assertIn("Not enough stock", no_stock.json()["error"])

        # Negative payment / unknown payment mode rejected
        neg_pay = self._post_checkout({
            "key": str(uuid.uuid4()),
            "items": [{"product": self.pen.pk, "qty": 1}],
            "payments": [{"mode": "cash", "amount": "-10"}],
        })
        self.assertEqual(neg_pay.status_code, 400)

        bad_mode = self._post_checkout({
            "key": str(uuid.uuid4()),
            "items": [{"product": self.pen.pk, "qty": 1}],
            "payments": [{"mode": "crypto", "amount": "118"}],
        })
        self.assertEqual(bad_mode.status_code, 400)

        # Unexpected server error returns clean JSON 500
        with patch("apps.sales.views.create_sale", side_effect=RuntimeError("boom")):
            err = self._post_checkout({"key": str(uuid.uuid4())})
        self.assertEqual(err.status_code, 500)
        self.assertIn("Server error", err.json()["error"])

    def test_pos_page_renders_sale_success_modal_and_receipt(self):
        self.client.force_login(self.user)
        res = self.client.get(reverse("pos"))
        self.assertEqual(res.status_code, 200)
        for text in ("Sale Successful", "Print Receipt", "View Sale Details", "New Sale", "pos-print-receipt", "Product Grid"):
            self.assertContains(res, text)

        # Dynamic payment modes obey StoreSettings.enabled_payment_modes()
        from apps.settings_app.models import StoreSettings
        from apps.tenants.models import Store
        cfg = StoreSettings.for_store(Store.for_shop(self.shop))
        cfg.pay_card = False
        cfg.pay_wallet = True
        cfg.default_pos_layout = "grid"
        cfg.save(update_fields=["pay_card", "pay_wallet", "default_pos_layout"])

        res2 = self.client.get(reverse("pos"))
        self.assertContains(res2, "Wallet")
        self.assertNotContains(res2, "quick('card')")
        self.assertContains(res2, 'posLayout: "grid"')

    def test_customer_credit_partial_payment_limit_and_void_reversal(self):
        from decimal import Decimal
        from apps.parties.models import CustomerCreditLedger
        from apps.settings_app.models import StoreSettings
        from apps.tenants.models import Store

        store = Store.for_shop(self.shop)
        cfg = StoreSettings.for_store(store)
        cfg.enable_customer_credit = True
        cfg.pay_credit = True
        cfg.allow_partial_payments = True
        cfg.enable_customer_credit_limit = True
        cfg.save()

        customer = Customer.objects.create(shop=self.shop, name="Udhar Client", credit_limit=Decimal("250.00"))
        self.client.force_login(self.user)

        # Guest cannot use credit
        guest_res = self._post_checkout({
            "key": str(uuid.uuid4()),
            "items": [{"product": self.pen.pk, "qty": 1}],
            "payments": [{"mode": "credit", "amount": "118.00"}],
        })
        self.assertEqual(guest_res.status_code, 400)
        self.assertIn("select a customer", guest_res.json()["error"].lower())

        # Partial sale: total 236 (2 pens), Cash 100 + Credit 136
        ok_res = self._post_checkout({
            "key": str(uuid.uuid4()),
            "customer": customer.pk,
            "items": [{"product": self.pen.pk, "qty": 2}],
            "payments": [{"mode": "cash", "amount": "100.00"}],
        })
        self.assertEqual(ok_res.status_code, 200)
        body = ok_res.json()
        self.assertEqual(body["paid_amount"], "100.00")
        self.assertEqual(body["due_amount"], "136.00")
        self.assertEqual(body["customer"]["credit_balance"], "136.00")

        sale = Sale.objects.get(pk=body["id"])
        self.assertEqual(Payment.objects.filter(sale=sale).count(), 1)
        self.assertEqual(CustomerCreditLedger.objects.filter(customer=customer).count(), 1)

        # Second credit sale for 118 -> 136 + 118 = 254 > 250 limit -> blocked
        limit_res = self._post_checkout({
            "key": str(uuid.uuid4()),
            "customer": customer.pk,
            "items": [{"product": self.pen.pk, "qty": 1}],
            "payments": [{"mode": "credit", "amount": "118.00"}],
        })
        self.assertEqual(limit_res.status_code, 400)
        self.assertIn("credit limit", limit_res.json()["error"].lower())

        # Voiding reverses customer credit balance cleanly
        void_sale(self.shop, sale.pk, user=self.user)
        customer.refresh_from_db()
        sale.refresh_from_db()
        self.assertEqual(customer.credit_balance, Decimal("0.00"))
        self.assertEqual(sale.due_amount, Decimal("0.00"))
        self.assertEqual(self.stock(), 5)

    def test_loyalty_points_earn_redeem_and_void_reversal(self):
        from decimal import Decimal
        from apps.settings_app.models import StoreSettings
        from apps.tenants.models import Store

        cfg = StoreSettings.for_store(Store.for_shop(self.shop))
        cfg.enable_loyalty_points = True
        cfg.loyalty_earn_per_100 = Decimal("5.00")
        cfg.loyalty_point_value = Decimal("2.00")
        cfg.save()

        customer = Customer.objects.create(shop=self.shop, name="Loyal User")

        # 1st bill: 236 -> earns (236 // 100) * 5 = 10 pts
        s1 = create_sale(self.shop, self.user, {
            "key": str(uuid.uuid4()),
            "customer": customer.pk,
            "items": [{"product": self.pen.pk, "qty": 2}],
            "payments": [{"mode": "cash", "amount": "236.00"}],
        })
        customer.refresh_from_db()
        self.assertEqual(s1.loyalty_points_earned, 10)
        self.assertEqual(customer.loyalty_points, 10)

        # Over-redeeming fails
        with self.assertRaises(SaleError):
            create_sale(self.shop, self.user, {
                "key": str(uuid.uuid4()),
                "customer": customer.pk,
                "redeem_points": 20,
                "items": [{"product": self.pen.pk, "qty": 1}],
                "payments": [{"mode": "cash", "amount": "118.00"}],
            })

        # 2nd bill: total 118, redeem 6 pts (₹12 off) -> payable 106 -> earns (106 // 100) * 5 = 5 pts
        s2 = create_sale(self.shop, self.user, {
            "key": str(uuid.uuid4()),
            "customer": customer.pk,
            "redeem_points": 6,
            "items": [{"product": self.pen.pk, "qty": 1}],
            "payments": [{"mode": "cash", "amount": "106.00"}],
        })
        customer.refresh_from_db()
        self.assertEqual(s2.loyalty_discount, Decimal("12.00"))
        self.assertEqual(s2.loyalty_points_redeemed, 6)
        self.assertEqual(s2.loyalty_points_earned, 5)
        self.assertEqual(customer.loyalty_points, 9)  # 10 - 6 + 5

        # Void 2nd bill -> restores back to 10 pts
        void_sale(self.shop, s2.pk, user=self.user)
        customer.refresh_from_db()
        self.assertEqual(customer.loyalty_points, 10)

    def test_store_scoped_invoice_sequence_across_branches(self):
        from apps.tenants.models import Store
        from .models import InvoiceSequence

        main = Store.for_shop(self.shop)
        b2 = Store.objects.create(shop=self.shop, name="Surat Branch", code="SRT", is_main=False)
        StockMovement.objects.create(shop=self.shop, store=b2, product=self.pen, qty=5, kind="opening")

        s_main = create_sale(self.shop, self.user, self.bill(1, 118), store=main)
        s_b2 = create_sale(self.shop, self.user, self.bill(1, 118), store=b2)

        self.assertEqual(s_main.invoice_no, s_b2.invoice_no)
        self.assertEqual(InvoiceSequence.objects.filter(shop=self.shop).count(), 2)
        self.assertEqual(InvoiceSequence.objects.get(shop=self.shop, store=main).last_no, 1)
        self.assertEqual(InvoiceSequence.objects.get(shop=self.shop, store=b2).last_no, 1)