# REPORT 1 — Executive Summary

> **Audit Scope:** Strictly read-only code and dependency inspection across all 12 Django apps (`accounts`, `cash`, `catalog`, `core`, `gst`, `parties`, `platform_admin`, `purchases`, `reports`, `sales`, `settings_app`, `tenants`) and `config/`. Payment gateway integrations and payment gateway security are excluded; internal POS payment, cash shift, credit/due, purchase payable, and refund workflows are covered. Items outside repository visibility (e.g., production reverse-proxy/TLS configuration) are marked **NOT VERIFIED**.

---

## Project Health & Architecture Overview

AH POS is a monolithic, multi-tenant **Django 6.1.4** SaaS application (`django-htmx` + Alpine.js + Tailwind CSS) using shared-database, row-level tenant isolation (`TenantModel` FK to `tenants.Shop` in `apps/core/models.py`) and branch-level scoping via `tenants.Store` and `TenantMiddleware` (`apps/core/middleware.py`).

- **Request & Tenant Pipeline:** `TenantMiddleware` attaches `request.shop`, `request.shop_settings`, `request.active_store` (checked against `user.can_access_all_branches()`), and `request.store_settings`, activates per-store/shop timezone, enforces tenant suspension and read-only support impersonation guards, tracks active sessions, and captures unhandled 500 errors into `PlatformErrorLog`.
- **Service-Layer Strength:** Core financial mutations reside in transactional service modules (`create_sale` / `void_sale` in `apps/sales/services.py`, `GSTCalculationService` in `apps/gst/services.py`, `apps/cash/services.py`, `apps/purchases/services.py`, `apps/parties/services.py`, `apps/catalog/transfers.py`) using `Decimal`, `@transaction.atomic`, `select_for_update()`, append-only `StockMovement` ledgers, and UUID checkout keys.
- **Database, Cache & Dependencies:** Configured in `config/settings.py` with **SQLite** (`db.sqlite3`), **in-process `LocMemCache`**, `ConsoleEmailBackend`, `DEBUG = True`, `ALLOWED_HOSTS = []`, and a hardcoded insecure `SECRET_KEY`. Runtime packages (`pip list`) are minimal: `Django 6.1.4`, `asgiref 3.13.0`, `django-htmx 1.29.0`, `python-decouple 3.8`, `sqlparse 0.6.1`, `tzdata 2026.6`.

| Dimension | Rating | Summary |
|---|---|---|
| **Architecture Quality** | Strong Core / Fragile Ops | Well-isolated `services.py` layer and good `Decimal` discipline, weakened by race-prone string sequence generators (`_next_*`), synchronous requests, and SQLite/`LocMemCache` defaults. |
| **Security Posture** | **Not Production-Ready** | Hardcoded `SECRET_KEY` + `DEBUG=True`, unvalidated `Product.image` / SVG logo uploads, privilege escalation in staff permission assignment, subscription self-upgrade without billing verification, SSRF in webhook retry, open redirect, missing login/2FA rate limits, and branch-level IDORs. |
| **Functional Maturity** | ~80% Core Complete | Strong POS billing, multi-branch stock transfers, supplier payables/returns, cash shifts, and Indian GST engine. Weak on expense tracking, offline/PWA resilience, batch/expiry tracking, full-fidelity backup/restore, and quotation/exchange workflows. |
| **Production Readiness** | **No (Go after P0)** | Fix P0 security & data-integrity defects and switch to PostgreSQL + Redis + hardened environment config before onboarding paying tenants. |
| **1,000-Tenant Scale** | **No (Current Config)** | Fails under concurrency/latency with SQLite, `LocMemCache`, unindexed `Sale`/`Purchase`/`Product` queries, dynamic `StockMovement` `Sum()` annotations on every product/POS request, and synchronous exports. |

---

## Top 10 Risks

1. **Insecure Production Settings:** Hardcoded `SECRET_KEY`, `DEBUG = True`, `ALLOWED_HOSTS = []`, missing HTTPS/cookie security flags (`config/settings.py` lines 23–28).
2. **Subscription Plan Self-Upgrade Bypass:** Business owners can activate paid plans cleanly without verified billing settlement (`apps/settings_app/views.py` lines 510–559).
3. **Privilege Escalation in Staff Management:** Any user granted `user_management` can assign `settings`, `gst_itc`, `cash_reopen`, etc. to custom roles (`apps/settings_app/views.py` lines 367–448).
4. **Arbitrary File Upload & Stored SVG XSS:** Unvalidated `ProductForm.image` (`FileField`) (`apps/catalog/forms.py` lines 34–48) and `.svg` logos (`apps/settings_app/store_forms.py` line 11).
5. **Double Stock/Refund Bug (`void_sale` after `SalesReturn`):** Voiding an invoice after partial `SalesReturn` restores full `item.qty` and full `cash_paid` (`apps/sales/services.py` lines 306–364).
6. **Cross-Branch Checkout & Record IDORs:** Branch-restricted staff can access/void/export other branches' sales, customers, purchases, and products via direct PKs (`apps/sales/views.py`, `apps/sales/services.py`, `apps/catalog/views.py`, `apps/catalog/transfer_views.py`).
7. **Support Impersonation Payables Path Bug:** `TenantMiddleware` checks `path.startswith("/payables/")`, missing `/purchases/payables/` (`apps/core/middleware.py` line 66 vs. `apps/purchases/urls.py` line 13).
8. **Sequence & Invoice Truncation Races:** `invoice_no[:20]` silent truncation (`apps/sales/services.py` line 216) plus unlocked `_next_*` reference generators across `cash`, `parties`, `purchases`, `catalog`, and `gst`.
9. **SSRF in Webhook Dispatch:** `retry_webhook_event` fetches arbitrary owner-supplied `webhook_url` including loopback/private IPs (`apps/platform_admin/services.py` lines 662–674).
10. **Scalability Ceiling (Dynamic Ledger Sums & Missing Indexes):** `StockMovement` `Sum()` across product/POS/dashboard calls + missing composite `(shop_id, ...)` indexes on `Sale`, `Purchase`, `Product`, and `Customer`.
