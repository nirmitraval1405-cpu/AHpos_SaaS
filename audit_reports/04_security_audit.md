# REPORT 4 — Security Audit (OWASP Top 10 Mapped)

---

## Critical Vulnerabilities

### 1. Hardcoded `SECRET_KEY`, `DEBUG = True`, Empty `ALLOWED_HOSTS`, & Missing HTTPS/Cookie Hardening *(OWASP A05)*
- **Component:** Django Configuration (`config/settings.py`, lines 23–28)
- **Root Cause:** `SECRET_KEY` is hardcoded as an insecure development literal, `DEBUG = True`, `ALLOWED_HOSTS = []`, and `SESSION_COOKIE_SECURE`, `CSRF_COOKIE_SECURE`, `SECURE_HSTS_SECONDS`, and `SECURE_SSL_REDIRECT` are omitted despite `python-decouple` being installed.
- **Attack Scenario:** Debug pages leak code, environment details, and SQL queries on error; hardcoded keys permit session/CSRF forgery across instances; unflagged cookies can be intercepted over plain HTTP.
- **Remediation:** Externalize secrets/flags using `decouple.config()`, fail closed when `DEBUG=False`, configure `ALLOWED_HOSTS`, HSTS, and secure/SameSite cookie flags.
- **Verification:** `manage.py check --deploy` passes with zero warnings in production mode.

### 2. Self-Service Subscription Plan Upgrade Without Billing Verification *(OWASP A04 / A01)*
- **Component:** Tenant Billing (`apps/settings_app/views.py`, lines 510–559)
- **Root Cause:** `update_subscription()` allows any tenant `Owner` to submit `plan=enterprise` and immediately sets `sub.plan = plan`, `sub.status = ACTIVE`, `renews_at = +365 days`, creating a `BillingInvoice(status="recorded")` without verified settlement or operator approval.
- **Attack Scenario:** A newly registered free tenant sends a single POST to `/settings/billing/` and unlocks paid Enterprise plans, multi-store quotas, and premium features immediately.
- **Remediation:** Paid plan changes initiated by tenants must create a `pending` upgrade/invoice state and only promote `sub.plan` / `ACTIVE` after verified payment settlement or operator approval.
- **Verification:** Integration test confirming POST to paid plan does not grant paid entitlements before confirmation.

---

## High Vulnerabilities

### 3. Privilege Escalation in Staff User & Module Permission Assignment *(OWASP A01)*
- **Component:** Staff Management (`apps/settings_app/views.py`, lines 367–448)
- **Root Cause:** Any user holding `user_management` (such as a Manager or Custom role) can create or edit users and assign arbitrary `module_permissions` (`settings`, `gst_manage`, `gst_itc`, `cash_reopen`, etc.) that the acting user themselves does not possess.
- **Attack Scenario:** A Manager with `user_management=True` (and `settings=False`, `cash_reopen=False`) creates a Custom user with all modules enabled, logs into that account, and bypasses role restrictions.
- **Remediation:** Enforce strict delegation ceiling: non-owners may only enable permissions they themselves hold (`actor.has_module_perm(k)`) and may not elevate users above their own privilege set.
- **Verification:** Test ensuring a non-owner returns HTTP 403 when attempting to grant an unowned permission.

### 4. Unrestricted File Upload (`Product.image`) & Stored SVG XSS (`Store.logo`) *(OWASP A03 / A04)*
- **Component:** Catalog & Store Forms (`apps/catalog/forms.py` lines 34–48, `apps/catalog/models.py` line 65, `apps/settings_app/store_forms.py` line 11)
- **Root Cause:** `ProductForm.image` uses raw `FileField` with zero extension, size, or MIME checks. `StoreInfoForm` explicitly allows `.svg` in `ALLOWED_LOGO_EXTS`. Uploaded files in `MEDIA_ROOT` are served from the same origin.
- **Attack Scenario:** An attacker uploads a malicious `.html` or `.svg` containing `<script>` tags as a product image or store logo; opening the `/media/...` URL executes JavaScript inside the authenticated origin, hijacking admin sessions.
- **Remediation:** Disallow `.svg` uploads, use Django `ImageField` with strict extension whitelist (`.png`, `.jpg`, `.jpeg`, `.webp`), 2 MB size cap, and `X-Content-Type-Options: nosniff` / isolated media domain or `Content-Disposition: attachment`.
- **Verification:** Test uploading `.html` and `.svg` files returns 400 validation errors.

### 5. Branch-Level IDOR Across Sales, Customers, Products & Stock Transfers *(OWASP A01)*
- **Component:** Multi-Branch Authorization (`apps/sales/views.py` lines 193–287, `apps/sales/services.py` lines 73–74, `apps/catalog/views.py` line 151, `apps/catalog/transfer_views.py` lines 173–199, `apps/parties/views.py` lines 125–169)
- **Root Cause:** List endpoints scope by `active_store`, whereas detail/action views (`sale_detail`, `sale_invoice_pdf`, `sale_void`, `product_edit`, `stock_adjust`, `customer_statement`, `transfer_receive`) filter only by `shop=request.shop`. `create_sale` queries `Product.objects.filter(shop=shop, pk__in=wanted)` without `.for_store(store)`.
- **Attack Scenario:** A branch-restricted Manager in Branch B guesses a sequential integer `pk` to download Branch A PDF invoices, void Branch A bills, sell Branch A-only products, or receive transfers destined for Branch A.
- **Remediation:** Enforce a shared `require_store_scope(request, obj.store)` guard across branch-owned entities and add `.for_store(store)` inside `create_sale()`.
- **Verification:** Automated cross-branch access tests confirming 403/404 for out-of-branch PKs.

### 6. Server-Side Request Forgery (SSRF) via Webhook URL *(OWASP A10)*
- **Component:** Webhooks (`apps/platform_admin/services.py` lines 662–674, `apps/settings_app/forms.py` lines 86–100)
- **Root Cause:** `IntegrationSettingsForm.webhook_url` accepts any `URLField`, and `retry_webhook_event` dispatches `urllib.request.urlopen()` with zero IP/hostname validation against loopback (`127.0.0.1`), private (`10.0.0.0/8`, `192.168.0.0/16`), or cloud metadata (`169.254.169.254`) addresses.
- **Attack Scenario:** A tenant saves an internal metadata or localhost URL in Integrations; triggering webhook delivery/retry probes internal host/cloud services.
- **Remediation:** Resolve hostnames and block private/loopback/link-local/reserved IP ranges both at form submission and right before outbound connection (disabling HTTP redirects).
- **Verification:** Unit tests verifying `127.0.0.1`, `10.0.0.5`, and `169.254.169.254` are rejected.

### 7. Platform Operator Login Bypasses 2FA & Has No Rate Limit *(OWASP A07)*
- **Component:** Platform & Tenant Auth (`apps/platform_admin/views.py` lines 70–98, `apps/accounts/views.py` lines 46–104)
- **Root Cause:** `platform_login()` authenticates and logs operators in directly without checking `user.two_factor_enabled` and without `@rate_limit_sensitive`. `ShopLoginView` and `verify_2fa` likewise lack rate limiting or TOTP attempt lockouts (1-in-10^6 6-digit code).
- **Attack Scenario:** Automated credential stuffing against `/platform/login/` or `/accounts/login/`, or brute-forcing TOTP codes on `/accounts/2fa/`.
- **Remediation:** Apply `@rate_limit_sensitive` / IP+account throttling on all login, signup, and 2FA endpoints; enforce TOTP checks inside `platform_login`; invalidate `pending_2fa_user_id` after 5 failed attempts.
- **Verification:** Tests asserting rate limit HTTP 429 and 2FA enforcement on platform operator login.

### 8. Support Impersonation Financial Restriction Misses `/purchases/payables/` *(OWASP A01)*
- **Component:** Middleware Privacy Guard (`apps/core/middleware.py` line 66 vs. `apps/purchases/urls.py` line 13)
- **Root Cause:** `TenantMiddleware` checks `path.startswith("/payables/")` to block financials when `support_allow_financials=False`, but payables URLs are mounted under `/purchases/payables/` and `/purchases/suppliers/`.
- **Attack Scenario:** Support staff impersonating a privacy-locked tenant can view supplier payables, outstanding bills, and account ledgers despite the owner restricting financial views.
- **Remediation:** Match `/purchases/payables/` and `/purchases/suppliers/` (and ideally match `resolver_match.url_name`).
- **Verification:** Impersonation test expecting `403` on `/purchases/payables/`.

---

## Medium Vulnerabilities

9. **Missing Re-Authentication on 2FA Disable & Key Rotation** *(OWASP A07)* — `apps/settings_app/views.py` (lines 294–303, 468–473): `totp_disable` and `rotate_integration_keys` require no current password or TOTP confirmation.
10. **Open Redirect via `HTTP_REFERER` in Batch Actions** *(OWASP A01)* — `apps/catalog/views.py` (line 69): `redirect(f"{request.META.get('HTTP_REFERER') or '/products/'}...")` redirects to unvalidated `HTTP_REFERER`. Validate via `url_has_allowed_host_and_scheme` or always redirect to `reverse("products")`.
11. **Plaintext Storage of API Keys, Woo Secrets & TOTP Secrets** *(OWASP A02)* — `apps/settings_app/models.py` (lines 69–77), `apps/accounts/models.py` (line 142): Credentials should be encrypted at rest and masked in UI responses.
12. **CSS Color Injection & Template `|safe` Hardening** *(OWASP A03)* — `templates/base.html` (lines 20–26), `apps/settings_app/store_forms.py` (lines 230–243): Validate `primary_color` and `secondary_color` strictly against `^#[0-9a-fA-F]{6}$`; replace raw `|safe` JS assignments with Django `json_script`.
13. **Deactivated Users Retain Active Sessions Until Expiry** *(OWASP A07)* — `apps/core/middleware.py`: Inactive users (`is_active=False`) should be forcibly logged out inside `TenantMiddleware` instead of waiting for session expiry.

---

## Low / Informational & Dependencies
- **Self-Service Password Reset Missing** (`apps/accounts/urls.py`): No forgot-password email flow.
- **Tenant Registration Anti-Abuse Missing** (`apps/accounts/views.py` `RegisterView`): No rate limit or abuse throttle against automated fake shop creation.
- **Dependency Scan (`pip list`):** `Django 6.1.4`, `asgiref 3.13.0`, `django-htmx 1.29.0`, `python-decouple 3.8`, `sqlparse 0.6.1`, `tzdata 2026.6`. Minimal dependency surface with no verified vulnerable third-party libraries installed, though `python-decouple` is unused in `config/settings.py` and Python `3.14` compatibility should be checked before adding compiled C packages (`psycopg`, `Pillow`, etc.).
