# REPORT 3 — Major Bug & Reliability Report

## Confirmed Bugs

### 1. Double Stock Restoration & Double Refund when Voiding a Partially Returned Sale
- **Module:** Sales / GST (`void_sale` vs. `create_sales_return`)
- **Files:** `apps/sales/services.py` (lines 306–364), `apps/gst/services.py` (lines 500–650)
- **Technical Explanation:** `create_sales_return()` increments `si.returned_qty` and adds positive `StockMovement` + cash refund while leaving `sale.is_void = False`. Subsequently calling `void_sale()` restores the full `item.qty` (ignoring `item.returned_qty`) and refunds full `sale.payments(mode="cash")` again without checking `SalesReturn` or voiding linked `CreditNote`s.
- **Business Impact:** Inflated inventory counts, double cash drawer outflow, and broken GST Credit Note reconciliation.
- **Severity:** **HIGH**
- **Recommended Solution:** Block `void_sale()` if `SalesReturn.objects.filter(sale=sale).exists()`, or restore only `item.returnable_qty` and deduct already-refunded amounts cleanly.

### 2. Invoice Number Truncation Causes Silent Collisions
- **Module:** Sales Billing
- **Files:** `apps/sales/services.py` (lines 214–221), `apps/sales/models.py` (line 25)
- **Technical Explanation:** `Sale.invoice_no` has `max_length=20`, and `create_sale()` truncates `invoice_no = cfg.invoice_format.format(...)[:20]`. Combined with `invoice_prefix` (up to 12 chars) and `store.code` (up to 30 chars) plus `/26-27/` + `0001`, trailing digits get cut off, causing duplicate `invoice_no` values and crashing checkout with `IntegrityError`.
- **Business Impact:** Complete POS checkout outage (`500` error) for tenants with longer prefixes/branch codes.
- **Severity:** **HIGH**
- **Recommended Solution:** Increase `Sale.invoice_no` `max_length` to 40–50 characters and validate max rendered length in `InvoiceSettingsForm`.

### 3. Non-Atomic Sequence Race Conditions Across Modules
- **Modules:** Cash, Parties, Purchases, Catalog Transfers, GST
- **Files:** `apps/cash/services.py` (lines 124–142), `apps/parties/services.py` (lines 25–33), `apps/purchases/services.py` (lines 53–79), `apps/catalog/transfers.py` (lines 27–35), `apps/gst/views.py` (lines 473, 513)
- **Technical Explanation:** `_next_shift_code`, `_next_movement_ref`, `_next_credit_ref`, `_next_bill_no`, `_next_payment_no`, `_next_return_no`, `_next_adj_no`, `_next_transfer_no`, `_next_credit_note_no`, and `_next_debit_note_no` compute numbers via `.count()` or string scans without locking the parent `Shop` or a dedicated sequence row. Concurrent transactions generate duplicate codes and hit `UniqueConstraint` `IntegrityError` (or duplicate `SADJ-*` entries, which lack a unique constraint).
- **Business Impact:** Concurrent operations fail with `500` errors under load.
- **Severity:** **MEDIUM**
- **Recommended Solution:** Use a row-locked `DocumentSequence` table per `(shop, doc_type, fy)` via `select_for_update()`.

### 4. Incomplete & Destructive JSON Backup / Restore
- **Module:** Settings / Data & Backup
- **File:** `apps/settings_app/services.py` (lines 69–202)
- **Technical Explanation:** `export_business_json()` omits `SaleItem`, `PurchaseItem`, `Payment`, `StockMovement`, `Store`, `StoreSettings`, `CashShift`, `CashMovement`, `CustomerCreditLedger`, `SupplierLedger`, and all `gst` models. `restore_business_json()` duplicates uncoded customers/suppliers and leaves restored products with zero stock.
- **Business Impact:** Tenants expecting full backup/restore lose stock levels, line items, cash history, and GST records.
- **Severity:** **HIGH**
- **Recommended Solution:** Build full normalized snapshot export/restore with checksums, or explicitly scope and rename the feature to "Catalog & Contacts Export" until full backup is implemented.

### 5. Unhandled `InvalidOperation` Crash in Sales Return Form
- **Module:** GST / Sales Returns
- **File:** `apps/gst/views.py` (lines 557–558)
- **Technical Explanation:** `if raw and Decimal(raw) > ZERO:` runs without `try/except InvalidOperation`.
- **Business Impact:** Non-numeric return qty input throws `500 Internal Server Error`.
- **Severity:** **LOW**
- **Recommended Solution:** Wrap parsing in `try/except InvalidOperation` and return a user-friendly form error.

### 6. Non-Transactional Product GST CSV Import
- **Module:** GST / HSN Management
- **File:** `apps/gst/views.py` (lines 259–290)
- **Technical Explanation:** `product_gst_csv_import()` reads unbounded upload bytes and updates rows one-by-one outside `@transaction.atomic`. Mid-file parsing failure leaves partial GST updates committed.
- **Severity:** **MEDIUM**
- **Recommended Solution:** Enforce a 5 MB upload cap, validate all CSV rows upfront, and wrap saves in `with transaction.atomic():`.

### 7. Inaccurate `Profit & Loss` Calculation
- **Module:** Reports
- **File:** `apps/reports/services.py` (lines 750–780)
- **Technical Explanation:** `rpt_profit_and_loss()` calculates COGS via `F("qty") * F("product__cost_price")` using current product cost instead of historical cost at sale time, omits `SalesReturn` reversals (`returned_qty`/credit notes), and lacks operating expenses.
- **Business Impact:** Profit figures shift retroactively whenever supplier cost prices change and overstate net margin when items are returned.
- **Severity:** **MEDIUM**
- **Recommended Solution:** Snapshot `cost_price` onto `SaleItem` at checkout, subtract returned sales/COGS, and deduct recorded expenses.

### 8. Deactivated Assigned Branch Falls Back to Main Branch
- **Module:** Multi-Store Context
- **Files:** `apps/core/middleware.py` (lines 107–110), `apps/tenants/models.py` (lines 81–102)
- **Technical Explanation:** If a staff member's assigned `user.store` is deactivated (`is_active=False`), `Store.for_shop(shop, store_id=user.store_id)` ignores the inactive store and falls back to Main Branch.
- **Severity:** **MEDIUM**
- **Recommended Solution:** When `user.store_id` is set, require that specific `Store` to be active; otherwise raise `PermissionDenied`.

### 9. Held Carts Leak Across Branches in Browser `localStorage`
- **Module:** POS Terminal UI
- **File:** `templates/sales/pos.html` (line 1105)
- **Technical Explanation:** `const HELD = "held-{{ request.shop.pk }}";` stores held carts globally by shop ID instead of `(shop_id, store_id)`.
- **Severity:** **LOW**
- **Recommended Solution:** Key by `held-{{ request.shop.pk }}-{{ active_store.pk }}` and consider server-side held bills.

### 10. Silent `sale_void` Errors & Uncaught SMTP Failures
- **Module:** Sales
- **File:** `apps/sales/views.py` (lines 258–287)
- **Technical Explanation:** `sale_void` catches `SaleError` and executes `pass` without user feedback; `sale_email` uses `fail_silently=False` with no exception handling.
- **Severity:** **LOW**
- **Recommended Solution:** Surface `SaleError` via `messages.error()` and handle mail delivery exceptions gracefully.

### 11. POS Live GST Preview Diverges from Authoritative Backend Engine
- **Module:** POS Terminal UI
- **File:** `templates/sales/pos.html` (lines 1160–1175)
- **Technical Explanation:** JS preview calculation ignores `Product.tax_inclusive` override, `cess_rate`, `is_exempt`, composition registration, and `GSTTaxRate` date schedules, causing pre-submit totals to differ from authoritative `GSTCalculationService` checkout totals.
- **Severity:** **MEDIUM**
- **Recommended Solution:** Expose resolved effective tax parameters (`gst`, `cess`, `inclusive`, `tax_category`) from `GSTCalculationService.resolve_product_tax()` in `pos_lookup` and `grid_products_json`.

---

## Potential Risks
- **Cash Shift Attribution Fallback:** `active_shift_for_checkout()` (`apps/cash/services.py` lines 148–160) falls back to any open shift in the branch if the current user doesn't own an open shift, potentially mixing Cashier B's sales into Cashier A's cash drawer when `allow_multiple_open_shifts=True`.
- **Loyalty Redemption Integer Rounding:** In `apps/sales/services.py` (lines 155–156), non-integer point-to-rupee ratios can award up to `₹0.50` extra discount per redemption due to integer rounding of `redeemed_used`.
