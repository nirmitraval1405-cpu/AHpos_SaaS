# REPORT 7 — Phase-Wise Implementation Roadmap

---

## Phase 0 — Critical Security & Data Integrity
- **Objective:** Close all launch-blocking vulnerabilities and prevent stock/cash/billing bypasses.
- **Tasks:**
  1. Externalize `SECRET_KEY`, `DEBUG`, `ALLOWED_HOSTS`, cookie flags, and HSTS via `python-decouple` in `config/settings.py`.
  2. Disable self-service `ACTIVE` upgrades to paid tiers in `update_subscription()`; introduce pending/verified upgrade confirmation.
  3. Enforce permission delegation ceiling in `manage_staff_user()`.
  4. Replace `Product.image` `FileField` with validated `ImageField`, remove `.svg` from `StoreInfoForm` logo extensions, enforce size caps.
  5. Block `void_sale()` on invoices with existing `SalesReturn` records (or void remaining `returnable_qty` only).
  6. Enforce branch-level access checks across `sale_detail`, `sale_void`, `sale_invoice_pdf`, `product_edit`, `stock_adjust`, `customer_statement`, `transfer_receive`, and `create_sale` product scope.
  7. Fix SSRF in `retry_webhook_event` / `IntegrationSettingsForm`, fix `/purchases/payables/` check in `TenantMiddleware`, remove unvalidated `HTTP_REFERER` redirect, cut off sessions of `is_active=False` users.
  8. Expand `Sale.invoice_no` length & validate `StoreSettings` color hex values (`^#[0-9a-fA-F]{6}$`).
  9. Add rate limiting on logins/2FA/signup and enforce TOTP 2FA on `/platform/login/`.
- **Dependencies:** None | **Complexity:** Medium | **Business Impact:** Critical | **Estimated Effort:** 8–11 developer-days
- **Acceptance Criteria:** `manage.py check --deploy` passes cleanly in production mode; security & cross-branch authorization tests pass 100%.

---

## Phase 1 — Core POS & Cash Reliability
- **Objective:** Eliminate concurrency collisions and close POS UX/calculation gaps.
- **Tasks:**
  1. Replace `_next_*` count/scan generators in `cash`, `parties`, `purchases`, `catalog`, and `gst` with a row-locked `DocumentSequence` counter.
  2. Sync resolved `GSTCalculationService` metadata (`gst`, `cess`, `inclusive`, `tax_category`) into `pos_lookup` and `grid_products_json` for accurate live cart totals.
  3. Scope POS `localStorage` held carts by `(shop_id, store_id)`.
  4. Require manager PIN/approval modal when `require_discount_approval=True` and enforce strict cashier shift ownership on multi-shift stores.
  5. Implement password reset flow (`accounts`) and fix `sale_void` UI messages / `sale_email` exception handling.
- **Dependencies:** Phase 0 | **Complexity:** Medium | **Business Impact:** High | **Estimated Effort:** 6–8 developer-days

---

## Phase 2 — Essential Retail Features
- **Objective:** Deliver missing everyday shopkeeper operations.
- **Tasks:**
  1. Build Operating Expense Management (`apps/expenses`) tied to Cash Out & Profit and Loss.
  2. Snapshot `cost_price` onto `SaleItem` at sale time and fix `rpt_profit_and_loss` (subtract sales returns & expenses).
  3. Implement Purchase Orders (create PO -> supplier approval -> convert to Purchase Bill/GRN).
  4. Implement Batch & Expiry tracking + `rpt_expiration_date` + stock-adjustment approval queue.
  5. Add a unified Staff Action Audit Log for discounts, voids, price edits, and stock adjustments.
- **Dependencies:** Phase 1 | **Complexity:** High | **Business Impact:** High | **Estimated Effort:** 14–18 developer-days

---

## Phase 3 — GST & Business Compliance Hardening
- **Objective:** Tighten edge-case robustness for Indian GST workflows.
- **Tasks:**
  1. Wrap `product_gst_csv_import` in `@transaction.atomic` with max file-size & dry-run row validation.
  2. Add `InvalidOperation` guard in `sales_return_create`.
  3. Add edge-case automated tests covering composite dealers, UTGST, reverse charge, and April 1 FY sequence rollover.
- **Dependencies:** Phase 1 | **Complexity:** Low | **Business Impact:** Medium | **Estimated Effort:** 3–4 developer-days

---

## Phase 4 — SaaS Management & Reporting Polish
- **Objective:** Complete subscription lifecycle controls, reliable exports, and secret protection.
- **Tasks:**
  1. Implement subscription trial-expiry / renewal-grace enforcement and scheduled management job.
  2. Upgrade `export_business_json` / `restore_business_json` to full-fidelity snapshots (or split into clearly named catalog/contact CSV importers).
  3. Encrypt stored API/Woo/TOTP secrets at rest and require re-authentication to disable 2FA or rotate secrets.
  4. Add XLSX & PDF export support to general `reports/`.
- **Dependencies:** Phase 0 | **Complexity:** Medium | **Business Impact:** Medium | **Estimated Effort:** 7–9 developer-days

---

## Phase 5 — Performance & 1,000+ Tenant Scalability
- **Objective:** Scale cleanly from 100 to 1,000–5,000 businesses under concurrent POS traffic.
- **Tasks:**
  1. Migrate default database & cache to PostgreSQL + Redis + connection pooling.
  2. Add composite `(shop_id, ...)` indexes on `Sale`, `SaleItem`, `Purchase`, `Product`, and `Customer`.
  3. Implement materialized `BranchStock` summary rows maintained alongside `StockMovement`.
  4. Paginate `product_list`, `party_list`, and `barcode_labels`.
  5. Optimize `DashboardView` (skip unauthorized financial queries, SQL `ExtractHour`, 60s tenant cache) and throttle `UserSession.last_seen` writes.
  6. Offload large CSV/PDF/XLSX/backup exports and notification emails to Celery/RQ background workers.
- **Dependencies:** Phases 0–2 | **Complexity:** High | **Business Impact:** Critical for Scale | **Estimated Effort:** 10–14 developer-days

---

## Phase 6 — Advanced Retail Expansion
- **Objective:** Capture higher-ARPU multi-store & specialty retail segments.
- **Tasks:**
  1. Product Size/Color Variant matrix (`enable_variants`).
  2. Customer Groups, Wholesale Tier Pricing & Quotations/Exchanges.
  3. FIFO / Weighted-Average Stock Valuation engine.
  4. Offline-first PWA POS (`Service Worker` + `IndexedDB` sync).
- **Dependencies:** Phases 2 & 5 | **Complexity:** High | **Business Impact:** Medium-High | **Estimated Effort:** 15–20 developer-days
