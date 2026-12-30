# REPORT 5 — Performance & Scalability Audit

> **Note:** No load tests were run during this read-only audit. All findings are **code-level performance risks** observed directly in source files.

---

## Hypothetical Scale Projection

- **10 Businesses:** Runs smoothly even on SQLite + `LocMemCache`.
- **100 Businesses:** Concurrent writes across tenants hit SQLite write-lock contention (`database is locked` during POS checkout bursts); per-request `UserSession` `UPDATE` adds constant write overhead; multi-worker Gunicorn/Uvicorn breaks rate limits and alert cache invalidation under `LocMemCache`.
- **500–1,000+ Businesses:** Material slowdown on Dashboard, POS lookup, Product list, Reports, and Platform Overview due to dynamic `StockMovement` aggregations, missing `(shop_id, ...)` indexes, unpaginated views, and synchronous CSV/PDF/XLSX report building.
- **5,000 Businesses:** Unviable without PostgreSQL + connection pooling, Redis cache/session backend, materialized branch stock balances, composite indexes, and async Celery/RQ workers.

---

## Identified Code-Level Bottlenecks

| Location | Inefficiency | Expected Scale Impact | Priority | Recommended Optimization |
|---|---|---|---|---|
| **Dynamic Stock Aggregation** (`apps/catalog/models.py`, lines 36–44) | `ProductQuerySet.with_stock()` dynamically sums `StockMovement.qty` across full historical ledger on POS lookup, Dashboard, Product list, Barcode labels & Reports | Linear slowdown as ledger grows; degrades POS checkout & search at >50k movements/shop | **P0** | Add a materialized `BranchStock(shop, store, product, qty)` table updated atomically alongside append-only `StockMovement` |
| **SQLite + In-Process `LocMemCache`** (`config/settings.py`, lines 75–89) | Single-writer SQLite DB and per-process `LocMemCache`; no `CONN_MAX_AGE` | Checkout lock errors across concurrent cashiers; cache & rate-limit divergence across WSGI workers | **P0** | Migrate to PostgreSQL (with `CONN_MAX_AGE` / PgBouncer) and Redis cache/session store |
| **Missing Hot Composite Indexes** (`apps/sales/models.py`, `apps/catalog/models.py`, `apps/purchases/models.py`) | `Sale` lacks indexes on `(shop, store, is_void, created_at)`; `Product` lacks `(shop, barcode)` & `(shop, name)`; `Customer` lacks `(shop, phone)` | Full table scans on Dashboard, GST registers, POS lookups, and analytics at 500+ tenants | **P0** | Add composite B-tree indexes prefixed with `shop_id` on all hot filter/sort keys |
| **Middleware Per-Request Writes** (`apps/core/middleware.py`, lines 80–86, 119–125) | `UserSession.objects.update(last_seen=...)` runs an `UPDATE` on every authenticated request; impersonation appends & saves `JSONField` on every GET | High DB write IOPS and row bloat during busy hours | **P1** | Throttle `UserSession.last_seen` updates (e.g., 5-min interval) and log impersonation actions cleanly via buffered/append-only rows |
| **Dashboard Redundant Work & Python Grouping** (`apps/core/views.py`, lines 44–53, 223–320) | Executes all revenue, top-product & pie queries even when `can_view_financials=False`; loops hourly sales in Python instead of SQL `ExtractHour` | Wastes DB CPU for cashiers and spikes memory on high-order days | **P1** | Skip financial queries when `not can_view_financials`; use `ExtractHour`; cache dashboard metrics for 30–60s per `(shop, store, range)` |
| **Unpaginated Lists & Synchronous Heavy Exports** (`apps/catalog/views.py` line 36, `apps/gst/services.py` line 938, `apps/settings_app/views.py` lines 569–601) | `product_list`, `party_list`, `barcode_labels`, and `export_backup` load all records without pagination; `build_gst_report` loads all `Sale` + `SaleItem` records in memory | High RAM usage and worker request timeouts on large catalogs or annual GST reports | **P1** | Add Django `Paginator` to catalog/customer lists; stream CSVs with `.iterator()` and move heavy PDF/XLSX/backup exports to background workers |
| **Platform Admin Loops & GET Writes** (`apps/platform_admin/views.py` lines 166–168, `apps/platform_admin/services.py` lines 140–240) | `tenant_list` triggers writes on GET (`ensure_defaults` + backfill loop); `build_overview_metrics` loops over every `ShopSubscription` for monthly MRR charts | Slow `/platform/` load once tenant count exceeds 1,000+ | **P1** | Move default plan seeding to startup/commands and aggregate KPI series cleanly in SQL/cached snapshots |
