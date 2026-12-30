import uuid
from datetime import date, timedelta
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse

from apps.accounts.models import User
from apps.cash.models import CashMovement
from apps.cash.services import open_shift
from apps.catalog.models import Category, Product, StockMovement
from apps.parties.models import Supplier, SupplierLedger
from apps.tenants.models import Shop, Store
from .models import Purchase, PurchaseAuditLog, PurchasePayment, PurchaseReturn, ZERO
from .services import (
    PurchaseError,
    adjust_supplier_ledger,
    approve_purchase_return,
    create_or_update_purchase,
    create_purchase_return,
    record_supplier_payment,
)


class SupplierPayablesAndPurchasesTests(TestCase):
    def setUp(self):
        self.shop = Shop.objects.create(name="Artyflakes Studio")
        self.store = Store.for_shop(self.shop)
        self.other_shop = Shop.objects.create(name="Competitor Shop")
        self.other_store = Store.for_shop(self.other_shop)

        self.owner = User.objects.create_user(
            username="owner", password="Password123!", shop=self.shop, role=User.Role.OWNER
        )
        self.manager = User.objects.create_user(
            username="manager", password="Password123!", shop=self.shop, role=User.Role.MANAGER
        )
        self.cashier = User.objects.create_user(
            username="cashier", password="Password123!", shop=self.shop, role=User.Role.CASHIER
        )
        self.other_owner = User.objects.create_user(
            username="other_owner", password="Password123!", shop=self.other_shop, role=User.Role.OWNER
        )

        self.cat = Category.objects.create(shop=self.shop, name="Resin")
        self.prod_a = Product.objects.create(
            shop=self.shop, store=self.store, category=self.cat,
            name="Epoxy A", sku="EP-A", cost_price="500.00", sell_price="900.00", gst_rate="18.00",
        )
        self.prod_b = Product.objects.create(
            shop=self.shop, store=self.store, category=self.cat,
            name="Pigment B", sku="PG-B", cost_price="200.00", sell_price="400.00", gst_rate="12.00",
        )
        self.supplier = Supplier.objects.create(
            shop=self.shop, store=self.store, name="Alpha Chemicals", phone="9998887776"
        )
        self.other_supplier = Supplier.objects.create(
            shop=self.other_shop, store=self.other_store, name="Secret Vendor"
        )

    def _create_posted_bill(self, bill_no="PB-001", qty=10, cost="500.00", gst="18.00", due_days=10):
        return create_or_update_purchase(
            self.shop,
            self.store,
            self.owner,
            supplier=self.supplier,
            bill_no=bill_no,
            date=date.today(),
            due_date=date.today() + timedelta(days=due_days),
            status=Purchase.Status.POSTED,
            items_data=[{"product": self.prod_a, "qty": qty, "cost_price": cost, "discount": 0, "gst_rate": gst}],
        )

    def test_draft_to_posted_purchase_and_stock_ledger_sync(self):
        draft = create_or_update_purchase(
            self.shop,
            self.store,
            self.owner,
            supplier=self.supplier,
            bill_no="PB-DRAFT",
            status=Purchase.Status.DRAFT,
            items_data=[{"product": self.prod_a, "qty": 5, "cost_price": "500.00", "gst_rate": "18.00"}],
        )
        self.assertEqual(draft.total, Decimal("2950.00"))
        self.assertEqual(self.prod_a.stock_for_store(self.store), Decimal("0.00"))
        self.supplier.refresh_from_db()
        self.assertEqual(self.supplier.payable_balance, Decimal("0.00"))

        # Edit draft & post
        posted = create_or_update_purchase(
            self.shop,
            self.store,
            self.owner,
            supplier=self.supplier,
            bill_no="PB-DRAFT",
            status=Purchase.Status.POSTED,
            items_data=[{"product": self.prod_a, "qty": 8, "cost_price": "500.00", "gst_rate": "18.00"}],
            purchase=draft,
        )
        self.assertEqual(posted.total, Decimal("4720.00"))
        self.assertEqual(self.prod_a.stock_for_store(self.store), Decimal("8.00"))
        self.supplier.refresh_from_db()
        self.assertEqual(self.supplier.payable_balance, Decimal("4720.00"))

    def test_partial_multi_full_payments_overpay_guard_and_idempotency(self):
        bill = self._create_posted_bill(bill_no="PB-100", qty=10, cost="100.00", gst="0.00")
        self.assertEqual(bill.total, Decimal("1000.00"))
        self.assertEqual(bill.payment_status, "unpaid")

        idem = str(uuid.uuid4())
        p1 = record_supplier_payment(
            self.shop, self.store, self.owner,
            supplier=self.supplier, purchase=bill, amount="400.00",
            payment_mode=PurchasePayment.Mode.UPI, idempotency_key=idem,
        )
        # Duplicate idempotency key returns existing without double-paying
        p1_dup = record_supplier_payment(
            self.shop, self.store, self.owner,
            supplier=self.supplier, purchase=bill, amount="400.00",
            payment_mode=PurchasePayment.Mode.UPI, idempotency_key=idem,
        )
        self.assertEqual(p1.pk, p1_dup.pk)

        bill.refresh_from_db()
        self.assertEqual(bill.paid_amount, Decimal("400.00"))
        self.assertEqual(bill.outstanding_amount, Decimal("600.00"))
        self.assertEqual(bill.payment_status, "partial")

        # Overpayment rejected
        with self.assertRaises(PurchaseError):
            record_supplier_payment(
                self.shop, self.store, self.owner,
                supplier=self.supplier, purchase=bill, amount="700.00",
            )

        # Open cash shift and settle remaining ₹600 in Cash -> triggers CASH_PAID_OUT
        shift = open_shift(self.shop, self.store, self.owner, opening_float="2000.00")
        record_supplier_payment(
            self.shop, self.store, self.owner,
            supplier=self.supplier, purchase=bill, amount="600.00",
            payment_mode=PurchasePayment.Mode.CASH,
        )
        bill.refresh_from_db()
        self.supplier.refresh_from_db()
        self.assertEqual(bill.outstanding_amount, Decimal("0.00"))
        self.assertEqual(bill.payment_status, "paid")
        self.assertEqual(self.supplier.payable_balance, Decimal("0.00"))

        cash_outs = CashMovement.objects.filter(
            shift=shift, movement_type=CashMovement.MovementType.CASH_PAID_OUT
        )
        self.assertEqual(cash_outs.count(), 1)
        self.assertEqual(cash_outs.first().amount, Decimal("600.00"))

    def test_posted_purchase_edit_delta_stock_audit_and_period_lock(self):
        bill = self._create_posted_bill(bill_no="PB-EDIT", qty=10, cost="100.00", gst="0.00")
        orig_moves = StockMovement.objects.filter(shop=self.shop, product=self.prod_a).count()
        self.assertEqual(orig_moves, 1)

        # Edit quantity from 10 -> 14 (+4 delta) and cost -> 110
        edited = create_or_update_purchase(
            self.shop,
            self.store,
            self.owner,
            supplier=self.supplier,
            bill_no="PB-EDIT",
            status=Purchase.Status.POSTED,
            items_data=[{"product": self.prod_a, "qty": 14, "cost_price": "110.00", "gst_rate": "0.00"}],
            purchase=bill,
            edit_reason="Supplier shipped 4 bonus/extra units",
        )
        self.assertEqual(edited.total, Decimal("1540.00"))
        self.assertEqual(self.prod_a.stock_for_store(self.store), Decimal("14.00"))
        # Original PURCHASE row untouched, new ADJUSTMENT row added
        moves = StockMovement.objects.filter(shop=self.shop, product=self.prod_a).order_by("id")
        self.assertEqual(moves.count(), 2)
        self.assertEqual(moves[0].kind, StockMovement.Kind.PURCHASE)
        self.assertEqual(moves[0].qty, Decimal("10.00"))
        self.assertEqual(moves[1].kind, StockMovement.Kind.ADJUSTMENT)
        self.assertEqual(moves[1].qty, Decimal("4.00"))

        self.supplier.refresh_from_db()
        self.assertEqual(self.supplier.payable_balance, Decimal("1540.00"))
        self.assertTrue(
            PurchaseAuditLog.objects.filter(purchase=edited, action="edited_posted").exists()
        )

        # Locking prevents further edits
        edited.is_locked = True
        edited.save(update_fields=["is_locked"])
        with self.assertRaises(PurchaseError):
            create_or_update_purchase(
                self.shop,
                self.store,
                self.owner,
                supplier=self.supplier,
                bill_no="PB-EDIT",
                status=Purchase.Status.POSTED,
                items_data=[{"product": self.prod_a, "qty": 12, "cost_price": "110.00"}],
                purchase=edited,
                edit_reason="Should fail",
            )

    def test_purchase_return_scenarios_a_b_c_and_credit_reconciliation(self):
        # Scenario A: Unpaid bill of ₹1,180 (10 * 100 + 18% GST)
        bill_a = self._create_posted_bill(bill_no="PB-A", qty=10, cost="100.00", gst="18.00")
        ret_a = create_purchase_return(
            self.shop, self.store, self.owner,
            purchase=bill_a, reason=PurchaseReturn.Reason.DAMAGED,
            items_data=[{"purchase_item_id": bill_a.items.first().pk, "qty": 2}],
            auto_approve=True,
        )
        # 2 * 100 = 200 + 18% GST (36) = 236
        self.assertEqual(ret_a.total, Decimal("236.00"))
        self.assertEqual(ret_a.payable_reduced, Decimal("236.00"))
        self.assertEqual(ret_a.supplier_credit_added, Decimal("0.00"))
        bill_a.refresh_from_db()
        self.assertEqual(bill_a.outstanding_amount, Decimal("944.00"))
        self.assertEqual(self.prod_a.stock_for_store(self.store), Decimal("8.00"))

        # Scenario B: Partial payment leaving ₹300 due, then return ₹500 (no GST bill)
        bill_b = create_or_update_purchase(
            self.shop, self.store, self.owner,
            supplier=self.supplier, bill_no="PB-B",
            status=Purchase.Status.POSTED,
            items_data=[{"product": self.prod_b, "qty": 10, "cost_price": "100.00", "gst_rate": "0.00"}],
        )
        record_supplier_payment(
            self.shop, self.store, self.owner,
            supplier=self.supplier, purchase=bill_b, amount="700.00",
        )
        ret_b = create_purchase_return(
            self.shop, self.store, self.owner,
            purchase=bill_b, reason=PurchaseReturn.Reason.EXCESS_QTY,
            items_data=[{"purchase_item_id": bill_b.items.first().pk, "qty": 5}],
            auto_approve=True,
        )
        self.assertEqual(ret_b.payable_reduced, Decimal("300.00"))
        self.assertEqual(ret_b.supplier_credit_added, Decimal("200.00"))
        bill_b.refresh_from_db()
        self.supplier.refresh_from_db()
        self.assertEqual(bill_b.outstanding_amount, Decimal("0.00"))
        self.assertEqual(bill_b.payment_status, "paid")
        self.assertEqual(self.supplier.credit_balance, Decimal("200.00"))

        # Scenario C: Fully paid bill return -> adds 100% to supplier.credit_balance
        bill_c = create_or_update_purchase(
            self.shop, self.store, self.owner,
            supplier=self.supplier, bill_no="PB-C",
            status=Purchase.Status.POSTED,
            items_data=[{"product": self.prod_b, "qty": 4, "cost_price": "100.00", "gst_rate": "0.00"}],
        )
        record_supplier_payment(
            self.shop, self.store, self.owner,
            supplier=self.supplier, purchase=bill_c, amount="400.00",
        )
        ret_c = create_purchase_return(
            self.shop, self.store, self.owner,
            purchase=bill_c, reason=PurchaseReturn.Reason.EXPIRED,
            items_data=[{"purchase_item_id": bill_c.items.first().pk, "qty": 1}],
            auto_approve=True,
        )
        self.assertEqual(ret_c.payable_reduced, Decimal("0.00"))
        self.assertEqual(ret_c.supplier_credit_added, Decimal("100.00"))
        self.supplier.refresh_from_db()
        self.assertEqual(self.supplier.credit_balance, Decimal("300.00"))

        # Apply ₹300 credit + ₹644 cash against bill_a (₹944 outstanding)
        record_supplier_payment(
            self.shop, self.store, self.owner,
            supplier=self.supplier, purchase=bill_a, amount="644.00", apply_credit="300.00",
        )
        bill_a.refresh_from_db()
        self.supplier.refresh_from_db()
        self.assertEqual(bill_a.outstanding_amount, Decimal("0.00"))
        self.assertEqual(self.supplier.payable_balance, Decimal("0.00"))
        self.assertEqual(self.supplier.credit_balance, Decimal("0.00"))

        # Verify Ledger balance_after reconciles identically to payable_balance - credit_balance
        latest = SupplierLedger.objects.filter(shop=self.shop, supplier=self.supplier).order_by("-created_at", "-id").first()
        self.assertEqual(latest.balance_after, Decimal("0.00"))

    def test_pending_return_requires_approval_before_stock_and_balance_change(self):
        bill = self._create_posted_bill(bill_no="PB-PEND", qty=5, cost="200.00", gst="0.00")
        ret = create_purchase_return(
            self.shop, self.store, self.manager,
            purchase=bill, reason=PurchaseReturn.Reason.QUALITY,
            items_data=[{"purchase_item_id": bill.items.first().pk, "qty": 2}],
            auto_approve=False,
        )
        self.assertEqual(ret.status, PurchaseReturn.Status.PENDING)
        self.assertEqual(self.prod_a.stock_for_store(self.store), Decimal("5.00"))

        # Approve now
        approve_purchase_return(self.shop, self.store, self.owner, return_id=ret.pk)
        ret.refresh_from_db()
        self.assertEqual(ret.status, PurchaseReturn.Status.APPROVED)
        self.assertEqual(self.prod_a.stock_for_store(self.store), Decimal("3.00"))

    def test_permissions_and_tenant_isolation(self):
        bill = self._create_posted_bill(bill_no="PB-SEC", qty=4, cost="250.00", gst="0.00")

        # Cashier denied all payables, payment, edit, return, ledger routes
        self.client.force_login(self.cashier)
        for url in [
            reverse("payables_dashboard"),
            reverse("supplier_bills"),
            reverse("supplier_payment_create"),
            reverse("purchase_edit", args=[bill.pk]),
            reverse("purchase_return_create", args=[bill.pk]),
            reverse("supplier_ledger", args=[self.supplier.pk]),
        ]:
            self.assertEqual(self.client.get(url).status_code, 403, f"Cashier should get 403 on {url}")

        # Custom manager with permission revoked gets 403
        self.manager.module_permissions = {"supplier_payment_record": False, "payables_view": True}
        self.manager.save(update_fields=["module_permissions"])
        self.client.force_login(self.manager)
        self.assertEqual(self.client.get(reverse("payables_dashboard")).status_code, 200)
        self.assertEqual(self.client.get(reverse("purchase_pay", args=[bill.pk])).status_code, 403)

        # Owner can render all new pages cleanly
        self.client.force_login(self.owner)
        for url in [
            reverse("purchases"),
            reverse("purchase_add"),
            reverse("purchase_detail", args=[bill.pk]),
            reverse("purchase_edit", args=[bill.pk]),
            reverse("purchase_pay", args=[bill.pk]),
            reverse("purchase_return_create", args=[bill.pk]),
            reverse("payables_dashboard"),
            reverse("supplier_bills"),
            reverse("supplier_payment_create"),
            reverse("supplier_payment_history"),
            reverse("purchase_returns_list"),
            reverse("purchase_return_select"),
            reverse("supplier_ledger", args=[self.supplier.pk]),
        ]:
            self.assertEqual(self.client.get(url).status_code, 200, f"Owner got non-200 on {url}")

        # Cross-tenant owner gets 404 on Shop A bill & ledger
        self.client.force_login(self.other_owner)
        self.assertEqual(self.client.get(reverse("purchase_detail", args=[bill.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse("supplier_ledger", args=[self.supplier.pk])).status_code, 404)

    def test_supplier_opening_balance_and_ledger_csv_export(self):
        self.client.force_login(self.owner)
        res = self.client.post(
            reverse("suppliers_add"),
            {
                "name": "Beta Plastics",
                "phone": "9000011111",
                "opening_balance": "1500.00",
                "is_active": True,
            },
        )
        self.assertEqual(res.status_code, 302)
        sup = Supplier.objects.get(shop=self.shop, name="Beta Plastics")
        self.assertEqual(sup.payable_balance, Decimal("1500.00"))
        self.assertTrue(
            SupplierLedger.objects.filter(shop=self.shop, supplier=sup, entry_type=SupplierLedger.EntryType.OPENING).exists()
        )

        # Ledger adjustment
        adjust_supplier_ledger(
            self.shop, self.store, self.owner,
            supplier=sup, adj_type=SupplierLedger.EntryType.DEBIT_ADJ,
            amount="250.00", note="Damaged packaging credit agreed",
        )
        sup.refresh_from_db()
        self.assertEqual(sup.payable_balance, Decimal("1250.00"))

        csv_res = self.client.get(reverse("supplier_ledger_export", args=[sup.pk]))
        self.assertEqual(csv_res.status_code, 200)
        self.assertIn("1500.00", csv_res.content.decode())
        self.assertIn("1250.00", csv_res.content.decode())

    def test_purchase_add_http_post_handles_blank_optional_fields_and_shows_errors(self):
        self.client.force_login(self.owner)
        # Posting with blank optional discount/gst/additional_charges succeeds and redirects to purchase_detail
        res = self.client.post(
            reverse("purchase_add"),
            {
                "supplier": self.supplier.pk,
                "bill_no": "",
                "date": date.today().isoformat(),
                "due_date": "",
                "status": Purchase.Status.POSTED,
                "discount": "",
                "additional_charges": "",
                "notes": "",
                "items-TOTAL_FORMS": "1",
                "items-INITIAL_FORMS": "0",
                "items-MIN_NUM_FORMS": "0",
                "items-MAX_NUM_FORMS": "1000",
                "items-0-product": self.prod_a.pk,
                "items-0-qty": "3",
                "items-0-cost_price": "400.00",
                "items-0-discount": "",
                "items-0-gst_rate": "",
            },
        )
        self.assertEqual(res.status_code, 302)
        p = Purchase.objects.get(shop=self.shop)
        self.assertEqual(p.total, Decimal("1200.00"))
        self.assertEqual(self.prod_a.stock_for_store(self.store), Decimal("3.00"))

        # Empty items submission shows error banner on form instead of failing silently
        bad = self.client.post(
            reverse("purchase_add"),
            {
                "supplier": self.supplier.pk,
                "status": Purchase.Status.POSTED,
                "items-TOTAL_FORMS": "1",
                "items-INITIAL_FORMS": "0",
                "items-MIN_NUM_FORMS": "0",
                "items-MAX_NUM_FORMS": "1000",
            },
        )
        self.assertEqual(bad.status_code, 200)
        self.assertContains(bad, "Please check the highlighted purchase fields and line items.")
