from django.test import TestCase
from django.urls import reverse

from apps.accounts.models import User
from apps.tenants.models import Shop
from .forms import ProductForm
from .models import Product, StockMovement


class CatalogTests(TestCase):
    def setUp(self):
        self.a = Shop.objects.create(name="A")
        self.b = Shop.objects.create(name="B")
        self.user = User.objects.create_user("a", password="x", shop=self.a, role="owner")
        self.mine = Product.objects.create(shop=self.a, name="Blue Pen", sku="P1", sell_price=10)
        self.other = Product.objects.create(shop=self.b, name="Secret Item", sku="P2", sell_price=10)
        self.client.force_login(self.user)

    def test_shop_isolation(self):
        r = self.client.get(reverse("products"))
        self.assertContains(r, "Blue Pen")
        self.assertNotContains(r, "Secret Item")
        r = self.client.get(reverse("product_edit", args=[self.other.pk]))
        self.assertEqual(r.status_code, 404)

    def test_stock_is_sum_of_movements(self):
        for qty in (10, -3):
            StockMovement.objects.create(shop=self.a, product=self.mine, qty=qty, kind="adjustment")
        self.assertEqual(Product.objects.with_stock().get(pk=self.mine.pk).stock, 7)

    def test_sku_unique_per_shop(self):
        data = {"name": "X", "sku": "P1", "sell_price": 1, "cost_price": 0,
                "gst_rate": 0, "reorder_level": 0}
        self.assertFalse(ProductForm(data, shop=self.a).is_valid())
        self.assertTrue(ProductForm(data, shop=self.b).is_valid())

    def test_per_branch_stock_and_inter_branch_transfer_lifecycle(self):
        from decimal import Decimal
        import uuid
        from apps.catalog.models import StockTransfer
        from apps.catalog.transfers import TransferError, cancel_transfer, create_transfer_request, dispatch_transfer
        from apps.sales.services import SaleError, create_sale
        from apps.tenants.models import Store

        main = Store.for_shop(self.a)
        b2 = Store.objects.create(shop=self.a, name="Branch 2", code="B2", is_main=False)
        StockMovement.objects.create(shop=self.a, product=self.mine, qty=10, kind="opening")

        self.assertEqual(Product.objects.with_stock(store=main).get(pk=self.mine.pk).stock, 10)
        self.assertEqual(Product.objects.with_stock(store=b2).get(pk=self.mine.pk).stock, 0)

        # Cannot sell from Branch 2 while its branch stock is 0
        with self.assertRaises(SaleError):
            create_sale(self.a, self.user, {
                "key": str(uuid.uuid4()),
                "items": [{"product": self.mine.pk, "qty": 1}],
                "payments": [{"mode": "cash", "amount": "10.00"}],
            }, store=b2)

        # Create transfer request via UI POST
        res = self.client.post(reverse("transfer_create"), {
            "from_store": main.pk,
            "to_store": b2.pk,
            "product_id": [str(self.mine.pk)],
            "qty": ["4"],
            "notes": "Weekly replenish",
        })
        self.assertEqual(res.status_code, 302)
        trf = StockTransfer.objects.get(shop=self.a)
        self.assertEqual(trf.status, StockTransfer.Status.REQUESTED)
        self.assertEqual(trf.transfer_no, "TRF-00001")

        # Cashier cannot dispatch, Owner can
        cashier = User.objects.create_user("c_inv", password="x", shop=self.a, role=User.Role.CASHIER)
        self.client.force_login(cashier)
        self.assertEqual(self.client.post(reverse("transfer_dispatch", args=[trf.pk])).status_code, 403)

        self.client.force_login(self.user)
        disp_res = self.client.post(reverse("transfer_dispatch", args=[trf.pk]), follow=True)
        self.assertEqual(disp_res.status_code, 200)
        trf.refresh_from_db()
        self.assertEqual(trf.status, StockTransfer.Status.IN_TRANSIT)
        self.assertEqual(Product.objects.with_stock(store=main).get(pk=self.mine.pk).stock, 6)
        self.assertEqual(Product.objects.with_stock(store=b2).get(pk=self.mine.pk).stock, 0)

        # Receive into Branch 2
        item = trf.items.first()
        rec_res = self.client.post(
            reverse("transfer_receive", args=[trf.pk]),
            {f"qty_received_{item.pk}": "4"},
            follow=True,
        )
        self.assertEqual(rec_res.status_code, 200)
        trf.refresh_from_db()
        self.assertEqual(trf.status, StockTransfer.Status.RECEIVED)
        self.assertEqual(Product.objects.with_stock(store=main).get(pk=self.mine.pk).stock, 6)
        self.assertEqual(Product.objects.with_stock(store=b2).get(pk=self.mine.pk).stock, 4)

        # Over-transfer beyond source stock fails
        too_much = create_transfer_request(
            self.a, self.user, from_store_id=main.pk, to_store_id=b2.pk,
            items=[{"product_id": self.mine.pk, "qty": 99}],
        )
        with self.assertRaises(TransferError):
            dispatch_transfer(self.a, too_much.pk, self.user)

        # Cancelling IN_TRANSIT transfer restores source stock
        trf2 = create_transfer_request(
            self.a, self.user, from_store_id=main.pk, to_store_id=b2.pk,
            items=[{"product_id": self.mine.pk, "qty": 2}], dispatch_now=True,
        )
        self.assertEqual(Product.objects.with_stock(store=main).get(pk=self.mine.pk).stock, 4)
        cancel_transfer(self.a, trf2.pk, self.user, reason="Wrong batch")
        self.assertEqual(Product.objects.with_stock(store=main).get(pk=self.mine.pk).stock, 6)

        # Cross-tenant isolation
        other_user = User.objects.create_user("b_owner", password="x", shop=self.b, role="owner")
        self.client.force_login(other_user)
        self.assertEqual(self.client.get(reverse("transfer_detail", args=[trf.pk])).status_code, 404)
        self.assertEqual(self.client.post(reverse("transfer_dispatch", args=[too_much.pk])).status_code, 404)