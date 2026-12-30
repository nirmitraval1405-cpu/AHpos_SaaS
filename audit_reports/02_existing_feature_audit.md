# REPORT 2 — Existing Feature Audit

Classification Legend: **Fully Implemented** | **Partially Implemented** | **Implemented but Buggy** | **Missing** | **Needs Improvement** | **Not Verified**

---

## A. Dashboard (`apps/core/views.py`)
- Sales overview (hourly/7d/30d SVG chart), revenue & category pie using store brand colors, low-stock items, top-selling products & customers, recent transactions: **Partially Implemented**
  - *Gaps*: Weekly comparison metric card, payment-method chart card, profit/margin KPI card, and cash-drawer quick widget are **Missing**.
  - *Inefficiency*: `DashboardView.get_context_data()` runs all financial DB queries even when `can_view_financials` is `False` (lines 255–320).

## B. POS & Billing (`apps/sales/`, `templates/sales/pos.html`)
- Fast product search / barcode scan, cart add/qty/price change, discounts, multiple payment modes, split/partial payments, customer selection, credit & loyalty earn/redeem, AJAX checkout modal, thermal & A4 PDF tax invoices: **Fully Implemented / Needs Improvement**.
- Hold & resume bills: **Implemented but Buggy** (`localStorage` key `held-{{ request.shop.pk }}` leaks across branches and devices).
- Quotations (`enable_quotations`), Exchanges (`enable_exchanges`), Discount Manager Approval (`require_discount_approval`): **Missing** (flags saved in `StoreSettings`, never enforced or wired in POS).
- Live POS GST preview: **Implemented but Buggy** (`pos.html` lines 1160–1175 ignores per-product `tax_inclusive`, `cess_rate`, `is_exempt`, and `GSTTaxRate` overrides; backend `GSTCalculationService` calculates the true values at checkout).
- Offline billing readiness: **Missing** (no Service Worker or IndexedDB offline invoice queue).

## C. Inventory Management (`apps/catalog/`)
- Product CRUD, categories, brands, SKU/barcode generation & validation (`Code128`/`EAN-13`/`EAN-8`/`UPC-A`/`QR`), bulk batch updates, barcode label/price tag designer & PDF export, append-only `StockMovement`, low-stock alerts, inter-branch stock transfers: **Fully Implemented**.
- Product variants (size/color matrix), multi-images, wholesale pricing, stock valuation (FIFO/LIFO/weighted average engine — `stock_valuation_method` field exists on `StoreSettings` only), batch numbers, expiry dates, serial numbers, stock-adjustment approval workflow (`require_adjustment_approval` flag exists only): **Missing / Partially Implemented** (`rpt_expiration_date` returns empty rows noting expiry is not tracked).

## D. Sales & Customer Management (`apps/parties/`, `apps/sales/`)
- Sales list/detail, WhatsApp/email receipt sharing, customer profiles, purchase history, credit sales (Udhar), credit limits, due collection & partial settlement, customer statement ledger, loyalty points: **Fully Implemented**.
- Sales returns & credit notes: **Implemented but Buggy** (interaction with `void_sale` causes double stock/cash reversal; missing `InvalidOperation` guard on manual qty input in `gst/views.py`).
- Customer groups / segmentation (`enable_customer_groups`): **Missing** (toggle exists on `StoreSettings`, no `CustomerGroup` model/logic).

## E. Purchase Management (`apps/purchases/`)
- Goods received / posted & draft supplier bills, bill editing with delta `StockMovement` + audit logs + accounting period locks, purchase returns (unpaid/partial/paid credit scenarios) + debit notes, full/partial/FIFO supplier payments, supplier ledger statements & CSV export: **Fully Implemented**.
- Standalone Purchase Orders (PO -> Goods Receipt -> Bill workflow): **Missing**.

## F. Cash Management & EOD (`apps/cash/`)
- Opening shift with float/denominations, Cash In/Out & reversals, automatic expected cash calculation (strictly separating cash vs UPI/card/bank), INR denomination counting, variance tracking + mandatory reason, closing & admin variance review, shift reopening with audit, CSV/PDF cashier audit export: **Fully Implemented** (concurrency sequence race on `_next_shift_code` / `_next_movement_ref`).

## G. GST & Taxation (`apps/gst/`)
- Centralized Decimal `GSTCalculationService`, CGST/SGST/IGST/UTGST/Cess, inclusive & exclusive pricing, invoice discount allocation, exempt/nil/non-gst/composition/unregistered, RCM flag, multi-GSTIN registrations, Mod-36 checksum validator, HSN/SAC master, CSV import/export, historical tax snapshots on `SaleItem`/`CreditNote`/`DebitNote`, strict ITC separation (`Eligible`/`Ineligible`/`Unverified`), and all 13 manual preparation reports (CSV/XLSX/PDF/JSON): **Fully Implemented** (minor concurrency & CSV transaction bugs noted in Report 3).

## H. Employee & Permission Management (`apps/accounts/`, `apps/settings_app/`)
- Owner/Admin/Manager/Cashier/Custom roles, 28 granular module permissions, branch-scoped staff visibility, login history, active session list/revoke, optional TOTP 2FA: **Partially Implemented / Insecure** (staff permission assignment lacks privilege ceiling; TOTP disable lacks password confirmation; general staff activity audit log outside Cash/GST/Purchase is **Missing**).

## I. Reports & Analytics (`apps/reports/`)
- 31 operational reports across Catalog, Customers, Sales, Purchase, Stock Return, Loss/Damage, Finance, and Stock Control with CSV export: **Fully Implemented** (`rpt_profit_and_loss` has COGS/returns bug; `rpt_expiration_date` is a stub; Excel/PDF exports exist in `gst/` and `cash/`, **Missing** on `reports/`).

## J. Store & General Settings (`apps/settings_app/`)
- Store info, branding, tax/invoice/receipt/payment/inventory/product/customer/sales/cash/timings, branch switcher & creation: **Fully Implemented**.
- Integrations (`woo_enabled`, `whatsapp_enabled`, `webhook_url`, `email_from_address`): **Partially Implemented** (settings & UI exist; automated sync workers for WooCommerce/WhatsApp are **Missing**).
- Data Backup & Restore (`export_business_json` / `restore_business_json`): **Implemented but Buggy** (incomplete backup scope drops line items, stock movements, stores, shifts, and GST records).
- Operating Expenses (`expenses` permission key exists in `PERMISSION_MODULES`): **Missing** (no dedicated `Expense` model/views).

## K. SaaS Administration (`apps/platform_admin/`)
- Tenant KPIs, MRR/ARR normalized analytics, tenant list/detail/suspend/reactivate/delete (delete cascade performance **NOT VERIFIED**), plans & temporary overrides, trial extension/conversion, consent-gated support impersonation with privacy toggles, error tracking & bulk resolution, webhook logs/retries, immutable platform audit trail: **Fully Implemented** (self-service plan upgrade bypasses billing verification; `/platform/login/` lacks 2FA enforcement & rate limiting; automated renewal/expiry billing cron is **Missing**).
