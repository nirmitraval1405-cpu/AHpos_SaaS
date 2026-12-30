from datetime import date
from decimal import Decimal
import uuid
import zipfile
from io import BytesIO

from django.test import TestCase
from django.urls import reverse

from apps.accounts.models import User
from apps.catalog.models import Category, Product, StockMovement
from apps.parties.models import Customer, Supplier
from apps.purchases.models import Purchase, PurchaseReturn
from apps.purchases.services import create_or_update_purchase, create_purchase_return
from apps.sales.models import Sale
from apps.sales.services import create_sale
from apps.settings_app.models import StoreSettings
from apps.tenants.models import Shop, Store
from .indian_states import make_valid_gstin, validate_gstin
from .models import CreditNote, DebitNote, GSTTaxRate, HSNCode, ITCAdjustment, SalesReturn
from .services import (
    GSTCalculationService,
    GST_REPORTS_BY_SLUG,
    amount_in_words_inr,
    build_gst_dashboard,
    build_gst_report,
    classify_purchase_itc,
    create_sales_return,
)


class GSTModuleTests(TestCase):
    def setUp(self):
        self.shop = Shop.objects.create(name="Gujarat Retail Co", gst_no=make_valid_gstin("24AABCU9603R1Z"))
        self.store = Store.for_shop(self.shop)
        self.store.state = "Gujarat"
        self.store.gst_no = self.shop.gst_no
        self.store.save()

        self.cfg = StoreSettings.for_store(self.store)
        self.cfg.state_code = "24"
        self.cfg.tax_calc_mode = "exclusive"
        self.cfg.save()

        self.other_shop = Shop.objects.create(name="Other State Shop")
        self.other_store = Store.for_shop(self.other_shop)
        self.other_owner = User.objects.create_user("other_gst", password="x", shop=self.other_shop, role=User.Role.OWNER)

        self.owner = User.objects.create_user("gst_owner", password="x", shop=self.shop, role=User.Role.OWNER)
        self.cashier = User.objects.create_user("gst_cashier", password="x", shop=self.shop, role=User.Role.CASHIER)

        self.cat = Category.objects.create(shop=self.shop, name="Hardware")
        self.p18 = Product.objects.create(
            shop=self.shop, store=self.store, category=self.cat,
            name="Resin 1kg", sku="RS-18", sell_price="1000.00", gst_rate="18.00",
            hsn_code="390730", unit="KG",
        )
        self.p5 = Product.objects.create(
            shop=self.shop, store=self.store, category=self.cat,
            name="Tea Pack", sku="TP-05", sell_price="200.00", gst_rate="5.00",
            hsn_code="0902", unit="PCS",
        )
        self.p_cess = Product.objects.create(
            shop=self.shop, store=self.store, category=self.cat,
            name="Aerated Drink", sku="AD-28", sell_price="100.00", gst_rate="28.00",
            cess_rate="12.00", hsn_code="2202", unit="BTL",
        )
        self.p_exempt = Product.objects.create(
            shop=self.shop, store=self.store, category=self.cat,
            name="Fresh Milk", sku="FM-00", sell_price="60.00", gst_rate="18.00",
            tax_category="exempt", is_exempt=True, hsn_code="0401", unit="LTR",
        )
        self.p_nil = Product.objects.create(
            shop=self.shop, store=self.store, category=self.cat,
            name="Salt Pack", sku="SL-00", sell_price="20.00", gst_rate="5.00",
            tax_category="nil_rated", hsn_code="2501", unit="PCS",
        )
        for p in (self.p18, self.p5, self.p_cess, self.p_exempt, self.p_nil):
            StockMovement.objects.create(shop=self.shop, store=self.store, product=p, qty=50, kind="opening")

        self.cust_intra = Customer.objects.create(
            shop=self.shop, store=self.store, name="Surat Buyer",
            state="Gujarat", state_code="24", tax_number=make_valid_gstin("24AAACH7409R1Z"),
        )
        self.cust_inter = Customer.objects.create(
            shop=self.shop, store=self.store, name="Mumbai Buyer",
            state="Maharashtra", state_code="27", tax_number=make_valid_gstin("27AAACM3025E1Z"),
        )
        self.supplier = Supplier.objects.create(
            shop=self.shop, store=self.store, name="ChemVendor",
            state="Gujarat", state_code="24", tax_number=make_valid_gstin("24AABCC1234D1Z"),
        )

    def test_gstin_format_and_checksum_validation(self):
        valid_g = make_valid_gstin("24AABCU9603R1Z")
        ok, info = validate_gstin(valid_g)
        self.assertTrue(ok)
        self.assertEqual(info["state_code"], "24")
        self.assertEqual(info["pan"], "AABCU9603R")

        bad_checksum = valid_g[:-1] + ("0" if valid_g[-1] != "0" else "1")
        ok2, info2 = validate_gstin(bad_checksum)
        self.assertFalse(ok2)
        self.assertIn("checksum", info2["error"].lower())

        ok3, _ = validate_gstin("INVALID123")
        self.assertFalse(ok3)

    def test_cgst_sgst_igst_utgst_cess_exempt_nil_discounts_fractional(self):
        # 1. Intra-state exclusive + fractional qty + cess + exempt + nil + invoice discount
        res_intra = GSTCalculationService.calculate_invoice(
            store=self.store,
            cfg=self.cfg,
            items=[
                {"product": self.p18, "qty": "1.50"},          # 1500.00 @ 18%
                {"product": self.p_cess, "qty": "2.00"},       # 200.00 @ 28% + 12% cess
                {"product": self.p_exempt, "qty": "1.00"},     # 60.00 @ 0% exempt
                {"product": self.p_nil, "qty": "2.00"},        # 40.00 @ 0% nil
            ],
            invoice_discount="90.00",
            customer=self.cust_intra,
            round_off=True,
        )
        self.assertEqual(res_intra["supply_type"], "intra")
        self.assertEqual(res_intra["gross_amount"], Decimal("1800.00"))
        self.assertEqual(res_intra["discount_amount"], Decimal("90.00"))
        self.assertEqual(res_intra["taxable_amount"], Decimal("1710.00"))
        self.assertEqual(res_intra["cgst"], res_intra["sgst"])
        self.assertEqual(res_intra["igst"], Decimal("0.00"))
        self.assertGreater(res_intra["cess"], Decimal("0.00"))

        # Exempt & Nil lines must have zero tax
        self.assertEqual(res_intra["lines"][2]["tax_amount"], Decimal("0.00"))
        self.assertEqual(res_intra["lines"][3]["tax_amount"], Decimal("0.00"))

        # 2. Inter-state IGST calculation
        res_inter = GSTCalculationService.calculate_invoice(
            store=self.store, cfg=self.cfg,
            items=[{"product": self.p18, "qty": "1"}],
            customer=self.cust_inter,
        )
        self.assertEqual(res_inter["supply_type"], "inter")
        self.assertEqual(res_inter["igst"], Decimal("180.00"))
        self.assertEqual(res_inter["cgst"], Decimal("0.00"))
        self.assertEqual(res_inter["final_amount"], Decimal("1180.00"))

        # 3. UTGST Union Territory calculation (Chandigarh "04")
        self.store.state = "Chandigarh"
        self.store.gst_no = make_valid_gstin("04AABCU9603R1Z")
        self.cfg.state_code = "04"
        res_ut = GSTCalculationService.calculate_invoice(
            store=self.store, cfg=self.cfg,
            items=[{"product": self.p5, "qty": "2"}],
            explicit_pos_code="04",
        )
        self.assertEqual(res_ut["supply_type"], "ut")
        self.assertEqual(res_ut["cgst"], Decimal("10.00"))
        self.assertEqual(res_ut["utgst"], Decimal("10.00"))
        self.assertEqual(res_ut["sgst"], Decimal("0.00"))

        # 4. Inclusive pricing verification
        res_incl = GSTCalculationService.calculate_invoice(
            store=self.store, cfg=self.cfg,
            items=[{"product": self.p18, "qty": "1", "unit_price": "118.00", "inclusive": True}],
            explicit_pos_code="04",
        )
        self.assertEqual(res_incl["taxable_amount"], Decimal("100.00"))
        self.assertEqual(res_incl["total_tax"], Decimal("18.00"))
        self.assertEqual(res_incl["final_amount"], Decimal("118.00"))

    def test_historical_invoice_integrity_sales_returns_and_credit_notes(self):
        # Create B2B intra-state sale at 18%
        sale = create_sale(
            self.shop,
            self.owner,
            {
                "key": str(uuid.uuid4()),
                "customer": self.cust_intra.pk,
                "items": [{"product": self.p18.pk, "qty": "2"}],
                "payments": [{"mode": "upi", "amount": "2360.00"}],
            },
            store=self.store,
        )
        self.assertEqual(sale.invoice_type, "b2b")
        self.assertEqual(sale.taxable_amount, Decimal("2000.00"))
        self.assertEqual(sale.cgst_amount, Decimal("180.00"))
        self.assertEqual(sale.sgst_amount, Decimal("180.00"))

        # Change product GST rate AFTER sale -> historical invoice & future return MUST use 18%
        self.p18.gst_rate = Decimal("5.00")
        self.p18.save(update_fields=["gst_rate"])
        sale.refresh_from_db()
        self.assertEqual(sale.cgst_amount, Decimal("180.00"))

        # Partial sales return of 1 unit -> reverses exactly 1000 taxable + 90 CGST + 90 SGST
        si = sale.items.first()
        sret = create_sales_return(
            self.shop, self.store, self.owner,
            sale=sale, items_data=[{"sale_item_id": si.pk, "qty": "1"}],
            reason="Damaged seal", refund_mode=SalesReturn.RefundMode.UPI,
        )
        self.assertEqual(sret.taxable_amount, Decimal("1000.00"))
        self.assertEqual(sret.cgst_amount, Decimal("90.00"))
        self.assertEqual(sret.sgst_amount, Decimal("90.00"))
        self.assertEqual(sret.total, Decimal("1180.00"))
        self.assertTrue(CreditNote.objects.filter(sales_return=sret).exists())
        # Stock restored (50 - 2 + 1 = 49)
        self.assertEqual(self.p18.stock_for_store(self.store), Decimal("49.00"))

    def test_purchase_itc_separation_debit_note_and_reports_exports(self):
        # Create posted purchase -> default ITC must be UNVERIFIED (not automatically Eligible!)
        bill = create_or_update_purchase(
            self.shop, self.store, self.owner,
            supplier=self.supplier, bill_no="PB-GST-1",
            status=Purchase.Status.POSTED,
            items_data=[{"product": self.p18, "qty": "2", "cost_price": "500.00", "gst_rate": "18.00", "hsn_code": "390730"}],
        )
        self.assertEqual(bill.itc_status, Purchase.ITCStatus.UNVERIFIED)
        self.assertEqual(bill.cgst_amount, Decimal("90.00"))
        self.assertEqual(bill.sgst_amount, Decimal("90.00"))

        today = date.today()
        dash_before = build_gst_dashboard(self.shop, today, today, store=self.store)
        self.assertEqual(dash_before["purchases"]["recorded_input_tax"], Decimal("180.00"))
        self.assertEqual(dash_before["purchases"]["eligible_itc"], Decimal("0.00"))
        self.assertEqual(dash_before["purchases"]["unverified_itc"], Decimal("180.00"))

        # Reclassify to Eligible ITC
        classify_purchase_itc(self.shop, bill.pk, Purchase.ITCStatus.ELIGIBLE, self.owner, reason="Matched GSTR-2B")
        self.assertTrue(ITCAdjustment.objects.filter(purchase=bill, new_status="eligible").exists())
        dash_after = build_gst_dashboard(self.shop, today, today, store=self.store)
        self.assertEqual(dash_after["purchases"]["eligible_itc"], Decimal("180.00"))

        # Purchase return approval automatically creates a Debit Note
        create_purchase_return(
            self.shop, self.store, self.owner,
            purchase=bill, reason=PurchaseReturn.Reason.DAMAGED,
            items_data=[{"purchase_item_id": bill.items.first().pk, "qty": "1"}],
            auto_approve=True,
        )
        self.assertTrue(DebitNote.objects.filter(shop=self.shop, purchase=bill).exists())

        # Create one sale & verify all 13 reports + CSV/XLSX/PDF/JSON + Tax Invoice PDF
        sale = create_sale(
            self.shop, self.owner,
            {"key": str(uuid.uuid4()), "items": [{"product": self.p5.pk, "qty": "1"}], "payments": [{"mode": "cash", "amount": "210.00"}]},
            store=self.store,
        )
        for slug in GST_REPORTS_BY_SLUG:
            data = build_gst_report(self.shop, slug, today, today, store=self.store)
            self.assertIn("columns", data)
            self.assertIn("rows", data)

        self.client.force_login(self.owner)
        # PDF Tax Invoice
        pdf_res = self.client.get(reverse("sale_invoice_pdf", args=[sale.pk]))
        self.assertEqual(pdf_res.status_code, 200)
        self.assertTrue(pdf_res.content.startswith(b"%PDF-1.4"))

        # XLSX, PDF, CSV, JSON exports on GSTR-1
        xlsx_res = self.client.get(reverse("gst:report_detail", args=["gstr1"]) + "?export=xlsx")
        self.assertEqual(xlsx_res.status_code, 200)
        with zipfile.ZipFile(BytesIO(xlsx_res.content)) as zf:
            self.assertIn("xl/worksheets/sheet1.xml", zf.namelist())

        r_pdf = self.client.get(reverse("gst:report_detail", args=["gstr1"]) + "?export=pdf")
        self.assertTrue(r_pdf.content.startswith(b"%PDF-1.4"))

        r_json = self.client.get(reverse("gst:report_detail", args=["gstr1"]) + "?export=json")
        self.assertEqual(r_json.status_code, 200)
        self.assertIn("b2b", r_json.json())

        # Tenant isolation & Cashier 403 enforcement
        self.client.force_login(self.cashier)
        for url_name in ("gst:overview", "gst:settings", "gst:rates", "gst:hsn", "gst:reports", "gst:itc"):
            self.assertEqual(self.client.get(reverse(url_name)).status_code, 403)

        self.client.force_login(self.other_owner)
        self.assertEqual(self.client.get(reverse("sale_invoice_pdf", args=[sale.pk])).status_code, 404)
        self.assertIn("Rupees Two Hundred Ten Only", amount_in_words_inr(Decimal("210.00")))
