from decimal import Decimal
import uuid

from django.test import TestCase
from django.urls import reverse

from apps.accounts.models import User
from apps.catalog.models import Product, StockMovement
from apps.sales.services import SaleError, create_sale, void_sale
from apps.settings_app.models import ShopSubscription, StoreSettings, SubscriptionPlan
from apps.tenants.models import Shop, Store
from .models import CashAuditLog, CashMovement, CashShift, ShiftClosing
from .services import (
    CashError,
    adjust_opening_float,
    calculate_shift_summary,
    close_shift,
    open_shift,
    record_movement,
    reopen_shift,
    reverse_movement,
)


class CashShiftTests(TestCase):
    def setUp(self):
        self.shop = Shop.objects.create(name="Artyflakes Retail")
        self.store1 = Store.for_shop(self.shop)
        self.store2 = Store.objects.create(shop=self.shop, name="Branch 2", code="BR2")
        self.owner = User.objects.create_user(username="owner1", password="Password123!", shop=self.shop, role=User.Role.OWNER)
        self.cashier1 = User.objects.create_user(username="cashier1", password="Password123!", shop=self.shop, role=User.Role.CASHIER)
        self.cashier2 = User.objects.create_user(username="cashier2", password="Password123!", shop=self.shop, role=User.Role.CASHIER)

        self.other_shop = Shop.objects.create(name="Other Shop")
        self.other_owner = User.objects.create_user(username="other_owner", password="Password123!", shop=self.other_shop, role=User.Role.OWNER)

        self.product = Product.objects.create(
            shop=self.shop, name="Resin", sku="RES-1", sell_price="100.00", gst_rate="0.00"
        )
        StockMovement.objects.create(shop=self.shop, product=self.product, qty=100, kind="opening")

    def test_open_shift_duplicate_prevention_and_multi_shift_setting(self):
        shift = open_shift(self.shop, self.store1, self.cashier1, opening_float="1500.00", notes="Morning shift")
        self.assertEqual(shift.status, CashShift.Status.OPEN)
        self.assertEqual(shift.opening_float, Decimal("1500.00"))
        self.assertTrue(CashAuditLog.objects.filter(shift=shift, action="shift_opened").exists())

        # Cannot open duplicate active shift in same store
        with self.assertRaises(CashError):
            open_shift(self.shop, self.store1, self.cashier1, opening_float="500.00")

        # Cashier cannot open shift on behalf of another cashier
        with self.assertRaises(CashError):
            open_shift(self.shop, self.store1, self.cashier1, cashier=self.cashier2, opening_float="500.00")

        # Owner can open shift on behalf of cashier2
        s2 = open_shift(self.shop, self.store1, self.owner, cashier=self.cashier2, opening_float="500.00")
        self.assertEqual(s2.opened_by_id, self.owner.pk)

        # Multiple shifts allowed for same cashier when enabled in StoreSettings
        cfg = StoreSettings.for_store(self.store1)
        cfg.allow_multiple_open_shifts = True
        cfg.save(update_fields=["allow_multiple_open_shifts"])
        s3 = open_shift(self.shop, self.store1, self.cashier1, opening_float="300.00")
        self.assertEqual(s3.status, CashShift.Status.OPEN)

    def test_movements_split_payments_upi_exclusion_and_void_refund_math(self):
        shift = open_shift(
            self.shop,
            self.store1,
            self.cashier1,
            denominations={"note:500.00": 2, "note:100.00": 5},  # 1000 + 500 = 1500
        )
        self.assertEqual(shift.opening_float, Decimal("1500.00"))

        # Cash In (+400), Credit Receipt (+200), Cash Out (-150), Cash Paid Out (-50)
        record_movement(self.shop, shift, self.cashier1, movement_type="cash_in", amount="400.00", reason="Owner float")
        mv_credit = record_movement(self.shop, shift, self.cashier1, movement_type="credit_receipt", amount="200.00", reason="Credit settled")
        record_movement(self.shop, shift, self.cashier1, movement_type="cash_out", amount="150.00", reason="Tea & courier")
        record_movement(self.shop, shift, self.cashier1, movement_type="cash_paid_out", amount="50.00", reason="Delivery tip")

        # Require reason on Cash Out
        with self.assertRaises(CashError):
            record_movement(self.shop, shift, self.cashier1, movement_type="cash_out", amount="25.00", reason="")

        # Split payment: ₹200 bill paid ₹300 Cash (100 change returned) + ₹100 UPI => Net drawer cash +100, non-cash +100!
        # Wait: let's do ₹200 bill paid ₹150 Cash (₹50 UPI) -> 0 change -> Cash +150, UPI +50
        create_sale(
            self.shop,
            self.cashier1,
            {
                "key": str(uuid.uuid4()),
                "items": [{"product": self.product.pk, "qty": 2}],
                "payments": [{"mode": "cash", "amount": "150.00"}, {"mode": "upi", "amount": "50.00"}],
            },
            store=self.store1,
        )

        # Excess cash tender: ₹100 bill paid ₹500 cash (₹400 change returned) => Net cash added to drawer = ₹100
        sale_cash = create_sale(
            self.shop,
            self.cashier1,
            {
                "key": str(uuid.uuid4()),
                "items": [{"product": self.product.pk, "qty": 1}],
                "payments": [{"mode": "cash", "amount": "500.00"}],
            },
            store=self.store1,
        )

        # Pure card sale: ₹200 Card => Excluded from drawer expected cash!
        sale_card = create_sale(
            self.shop,
            self.cashier1,
            {
                "key": str(uuid.uuid4()),
                "items": [{"product": self.product.pk, "qty": 2}],
                "payments": [{"mode": "card", "amount": "200.00"}],
            },
            store=self.store1,
        )

        # Void the card sale => 0 cash refund impact on drawer
        void_sale(self.shop, sale_card.pk, user=self.owner)
        # Void the ₹100 cash sale => records -100 cash_refund in shift
        void_sale(self.shop, sale_cash.pk, user=self.owner)

        # Cashier cannot reverse a movement; Owner can reverse credit receipt (-200)
        with self.assertRaises(CashError):
            reverse_movement(self.shop, mv_credit.pk, self.cashier1, "Mistake")
        reverse_movement(self.shop, mv_credit.pk, self.owner, "Duplicate credit entry")

        summary = calculate_shift_summary(shift)
        # Opening 1500 + CashSales (150 + 100 = 250) + CashIn 400 + CreditReceipts 0 - Refunds 100 - CashOut 150 - PaidOut 50 = 1850
        self.assertEqual(summary["cash_sales"], Decimal("250.00"))
        self.assertEqual(summary["cash_refunds"], Decimal("100.00"))
        self.assertEqual(summary["credit_receipts"], Decimal("0.00"))
        self.assertEqual(summary["non_cash_sales"], Decimal("250.00"))
        self.assertEqual(summary["expected_cash"], Decimal("1850.00"))

    def test_require_opening_cash_enforced_at_checkout(self):
        cfg = StoreSettings.for_store(self.store1)
        cfg.require_opening_cash = True
        cfg.save(update_fields=["require_opening_cash"])

        with self.assertRaises(SaleError):
            create_sale(
                self.shop,
                self.cashier1,
                {
                    "key": str(uuid.uuid4()),
                    "items": [{"product": self.product.pk, "qty": 1}],
                    "payments": [{"mode": "cash", "amount": "100.00"}],
                },
                store=self.store1,
            )

        open_shift(self.shop, self.store1, self.cashier1, opening_float="100.00")
        sale = create_sale(
            self.shop,
            self.cashier1,
            {
                "key": str(uuid.uuid4()),
                "items": [{"product": self.product.pk, "qty": 1}],
                "payments": [{"mode": "cash", "amount": "100.00"}],
            },
            store=self.store1,
        )
        self.assertIsNotNone(sale.shift_id)

    def test_denominations_variance_closing_pending_lock_and_duplicate_prevent(self):
        shift = open_shift(self.shop, self.store1, self.cashier1, opening_float="1000.00")
        shift.has_pending_ops = True
        shift.save(update_fields=["has_pending_ops"])

        # Cannot close while pending POS op is active
        with self.assertRaises(CashError):
            close_shift(self.shop, shift.pk, self.cashier1, denominations={"note:500.00": 2})

        shift.has_pending_ops = False
        shift.save(update_fields=["has_pending_ops"])

        # Variance (counted 900 vs expected 1000 -> -100 Cash Short) requires explanation
        with self.assertRaises(CashError):
            close_shift(self.shop, shift.pk, self.cashier1, denominations={"note:500.00": 1, "note:200.00": 2})

        closing = close_shift(
            self.shop,
            shift.pk,
            self.cashier1,
            denominations={"note:500.00": 1, "note:200.00": 2},
            variance_reason="Paid emergency stationery",
        )
        self.assertEqual(closing.expected_cash, Decimal("1000.00"))
        self.assertEqual(closing.counted_cash, Decimal("900.00"))
        self.assertEqual(closing.variance, Decimal("-100.00"))
        self.assertEqual(closing.variance_status, ShiftClosing.VarianceStatus.SHORT)
        self.assertEqual(closing.review_status, ShiftClosing.ReviewStatus.REQUIRES_REVIEW)

        # Duplicate close blocked
        with self.assertRaises(CashError):
            close_shift(self.shop, shift.pk, self.cashier1, denominations={"note:500.00": 2})

        # EOD report & PDF
        self.client.force_login(self.cashier1)
        rep = self.client.get(reverse("cash_shift_report", args=[shift.pk]))
        self.assertEqual(rep.status_code, 200)
        self.assertContains(rep, "Paid emergency stationery")
        pdf = self.client.get(reverse("cash_shift_report", args=[shift.pk]) + "?format=pdf")
        self.assertEqual(pdf.status_code, 200)
        self.assertTrue(pdf.content.startswith(b"%PDF-1.4"))

    def test_permissions_store_isolation_entitlements_and_reopen_audit(self):
        shift = open_shift(self.shop, self.store1, self.cashier1, opening_float="1000.00")

        # Cross-tenant isolation
        self.client.force_login(self.other_owner)
        self.assertEqual(self.client.get(reverse("cash_shift_detail", args=[shift.pk])).status_code, 404)

        # Store 2 active shift stays isolated from Store 1
        s2 = open_shift(self.shop, self.store2, self.cashier1, opening_float="200.00")
        self.assertNotEqual(shift.pk, s2.pk)

        # Cashier cannot access admin audit or adjust opening float or reopen shift
        with self.assertRaises(CashError):
            adjust_opening_float(self.shop, shift.pk, self.cashier1, "1200.00", "Unauthorized")

        self.client.force_login(self.cashier1)
        self.assertEqual(self.client.get(reverse("cash_audit")).status_code, 403)
        # Cashier1 cannot inspect cashier2's shift
        s_c2 = open_shift(self.shop, self.store1, self.cashier2, opening_float="300.00")
        self.assertEqual(self.client.get(reverse("cash_shift_detail", args=[s_c2.pk])).status_code, 403)

        closing = close_shift(self.shop, shift.pk, self.cashier1, denominations={"note:500.00": 2})

        # Starter plan blocks Pro cash_audit and cash_reopen even for owner
        self.client.force_login(self.owner)
        self.assertEqual(self.client.get(reverse("cash_audit")).status_code, 403)
        self.client.post(reverse("cash_reopen_shift", args=[shift.pk]), {"reason": "Need correction"})
        shift.refresh_from_db()
        self.assertEqual(shift.status, CashShift.Status.CLOSED)

        # Upgrade to Pro plan -> cash_audit, CSV/PDF export, review variance & reopen shift enabled
        SubscriptionPlan.ensure_defaults()
        pro = SubscriptionPlan.objects.get(code="pro")
        sub = ShopSubscription.for_shop(self.shop)
        sub.plan = pro
        sub.save()

        audit_res = self.client.get(reverse("cash_audit"))
        self.assertEqual(audit_res.status_code, 200)
        self.assertContains(audit_res, shift.shift_code)

        csv_res = self.client.get(reverse("cash_export_csv"))
        self.assertEqual(csv_res.status_code, 200)
        self.assertIn(b"Expected", csv_res.content)

        pdf_res = self.client.get(reverse("cash_export_pdf"))
        self.assertEqual(pdf_res.status_code, 200)
        self.assertTrue(pdf_res.content.startswith(b"%PDF-1.4"))

        # Reopen with audit trail + adjust opening float
        reopen_shift(self.shop, shift.pk, self.owner, "Recount required")
        shift.refresh_from_db()
        self.assertEqual(shift.status, CashShift.Status.OPEN)
        self.assertTrue(CashAuditLog.objects.filter(shift=shift, action="shift_reopened").exists())

        adjust_opening_float(self.shop, shift.pk, self.owner, "1100.00", "Verified morning float slip")
        shift.refresh_from_db()
        self.assertEqual(shift.opening_float, Decimal("1100.00"))
        self.assertTrue(CashAuditLog.objects.filter(shift=shift, action="opening_adjusted").exists())
