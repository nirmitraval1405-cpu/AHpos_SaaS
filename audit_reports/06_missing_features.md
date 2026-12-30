# REPORT 6 — Missing Features & Product Roadmap Prioritization

---

## P0 — Critical (Fix Before Onboarding Paying Customers)
- Production configuration hardening (`.env`, `DEBUG=False`, PostgreSQL, Redis, HTTPS/cookie flags).
- Fix self-service subscription upgrade bypass, privilege escalation in staff management, SSRF in webhook retry, and unvalidated file/SVG uploads.
- Fix `void_sale()` double-restoration bug, `Sale.invoice_no` length truncation, and cross-branch IDORs.

---

## P1 — High Priority (Essential for Commercially Competitive Retail POS)

1. **Operating Expense Management**
   - *Problem Solved:* Currently only cash-drawer `Cash Out` exists without categorized business expenses (rent, utilities, salaries, freight); P&L reports reflect gross profit only.
   - *Modules Affected:* New `apps/expenses` (or `cash` extension using existing `expenses` permission key) + `apps/reports/services.py`.
   - *Complexity:* Medium | *Suggested Phase:* Phase 2

2. **Purchase Orders (PO) Workflow**
   - *Problem Solved:* Store owners must raise POs to suppliers before goods arrive, then convert received items to Purchase Bills with variance checking.
   - *Modules Affected:* `apps/purchases`.
   - *Complexity:* Medium | *Suggested Phase:* Phase 2

3. **Batch Numbers, Expiry Dates & Stock Adjustment Approvals**
   - *Problem Solved:* `StoreSettings` flags (`enable_batch_tracking`, `enable_expiry_tracking`, `require_adjustment_approval`) exist in UI, and `rpt_expiration_date` returns an empty stub. Crucial for grocery, pharmacy, cosmetics, and FMCG retail.
   - *Modules Affected:* `apps/catalog`, `apps/purchases`, `apps/sales`, `apps/reports`.
   - *Complexity:* High | *Suggested Phase:* Phase 2

4. **Reliable Full Backup Export / Restore**
   - *Problem Solved:* Current `export_business_json` drops line items, stock ledger, shifts, branches, and GST records.
   - *Modules Affected:* `apps/settings_app`.
   - *Complexity:* Medium | *Suggested Phase:* Phase 4

5. **Self-Service Password Reset & Unified Staff Action Audit Log**
   - *Problem Solved:* Shop users cannot recover forgotten passwords independently, and owners lack a unified audit log for price edits, product deletions, and manual discounts.
   - *Modules Affected:* `apps/accounts`, `apps/core`.
   - *Complexity:* Low-Medium | *Suggested Phase:* Phase 1 / Phase 2

6. **Manager Discount Approval & Sales Quotations (`require_discount_approval`, `enable_quotations`)**
   - *Problem Solved:* Store settings expose these toggles, but POS neither prompts for manager override PIN nor supports Estimates/Quotations.
   - *Modules Affected:* `apps/sales`.
   - *Complexity:* Medium | *Suggested Phase:* Phase 1 / Phase 6

---

## P2 — Medium Priority (Experience & Retention Improvements)
- **Product Variant Matrix** (Size/Color parent-child SKUs — `enable_variants` flag exists): Complexity High (Phase 6).
- **FIFO / Weighted-Average Stock Valuation Engine** (`stock_valuation_method` flag exists): Complexity High (Phase 6).
- **Background Worker Integration (Celery/RQ + Redis)** for async GST/XLSX/PDF exports, daily sales email digests (`notify_daily_summary`), and WooCommerce sync (`woo_enabled`): Complexity Medium (Phase 5).
- **Excel/PDF Exports on General `reports/`** matching `gst/` quality: Complexity Low (Phase 4).
- **Customer Groups & Wholesale Tier Pricing** (`enable_customer_groups`, `enable_wholesale_pricing`): Complexity Medium (Phase 6).

---

## P3 — Future Enhancements (Wait Until Scaled Customer Base)
- **Offline-First PWA POS (`Service Worker` + `IndexedDB`)**: Enables billing during internet outages using existing UUID `Sale.key` idempotency. Complexity High (Phase 6).
- **Exchanges Workflow (`enable_exchanges`) & Gift Cards / Store Vouchers**: Complexity Medium (Phase 6).
- **Direct ESC/POS WebUSB / Local Print Bridge** for silent thermal printing & weighing scales: Complexity Medium-High (Phase 6).

---

## What Should NOT Be Built Yet
- **Offline PWA Mode** before online PostgreSQL/branch/security architecture is rock-solid.
- **Two-Way Real-Time WooCommerce Inventory Sync** or **Full Double-Entry General Ledger** before core retail billing, expenses, and PO flows stabilize.
- **AI Demand Forecasting / CRM Drip Marketing Campaigns** — low ROI before 50–100 active paying stores prove daily retention.
