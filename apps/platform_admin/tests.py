from datetime import timedelta
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.settings_app.entitlements import has_entitlement
from apps.settings_app.models import BillingInvoice, ShopSubscription, SubscriptionPlan, SupportTicket
from apps.settings_app.permissions import PlanLimitError, check_plan_limit
from apps.tenants.models import Shop
from .models import ImpersonationSession, PlatformAuditLog, PlatformErrorLog, SubscriptionOverride, WebhookEventLog
from .services import build_overview_metrics, capture_error_log, redact_sensitive, retry_webhook_event


class PlatformOperatorTests(TestCase):
    def setUp(self):
        SubscriptionPlan.ensure_defaults()
        self.starter = SubscriptionPlan.objects.get(code="starter")
        self.pro = SubscriptionPlan.objects.get(code="pro")

        self.operator = User.objects.create_user(
            username="saas_op",
            password="OpPassword123!",
            is_superuser=True,
            is_staff=True,
            is_platform_operator=True,
            shop=None,
        )
        self.shop = Shop.objects.create(name="Beta Retail", email="beta@example.com")
        self.owner = User.objects.create_user(
            username="beta_owner",
            password="Password123!",
            shop=self.shop,
            role=User.Role.OWNER,
        )
        self.sneaky_admin = User.objects.create_user(
            username="sneaky_admin",
            password="Password123!",
            shop=self.shop,
            role=User.Role.ADMIN,
            is_superuser=True,
            is_platform_operator=False,
        )

    def test_strict_operator_auth_and_tenant_admin_isolation(self):
        # Unauthenticated redirects to platform login
        self.assertRedirects(self.client.get(reverse("platform:overview")), reverse("platform:login"))

        # Tenant owner & even tenant-scoped superuser without platform flag get 403
        for tenant_user in (self.owner, self.sneaky_admin):
            self.client.force_login(tenant_user)
            for name in ("platform:overview", "platform:tenants", "platform:plans", "platform:audit", "platform:webhooks"):
                self.assertEqual(self.client.get(reverse(name)).status_code, 403)
            self.assertEqual(
                self.client.post(reverse("platform:tenant_suspend", args=[self.shop.pk]), {"reason": "hack"}).status_code,
                403,
            )

        # Platform login rejects tenant admin and allows real operator
        bad = self.client.post(reverse("platform:login"), {"username": "sneaky_admin", "password": "Password123!"})
        self.assertContains(bad, "Access denied")

        ok = self.client.post(reverse("platform:login"), {"username": "saas_op", "password": "OpPassword123!"})
        self.assertRedirects(ok, reverse("platform:overview"))
        self.assertTrue(PlatformAuditLog.objects.filter(action="operator.login", admin_user=self.operator).exists())

    def test_tenant_suspension_reactivation_and_safe_deletion(self):
        self.client.force_login(self.operator)
        # Suspend requires reason
        no_reason = self.client.post(reverse("platform:tenant_suspend", args=[self.shop.pk]), {"reason": ""})
        self.assertEqual(no_reason.status_code, 302)
        self.shop.refresh_from_db()
        self.assertTrue(self.shop.is_active)

        self.client.post(reverse("platform:tenant_suspend", args=[self.shop.pk]), {"reason": "Unpaid invoice"})
        self.shop.refresh_from_db()
        self.assertFalse(self.shop.is_active)
        self.assertEqual(ShopSubscription.for_shop(self.shop).status, ShopSubscription.Status.SUSPENDED)

        # Suspended tenant user is blocked from dashboard and login
        self.client.force_login(self.owner)
        self.assertEqual(self.client.get(reverse("dashboard")).status_code, 403)
        self.client.logout()
        bad_login = self.client.post(reverse("accounts:login"), {"username": "beta_owner", "password": "Password123!"})
        self.assertContains(bad_login, "suspended")

        # Reactivate restores access
        self.client.force_login(self.operator)
        self.client.post(reverse("platform:tenant_reactivate", args=[self.shop.pk]))
        self.shop.refresh_from_db()
        self.assertTrue(self.shop.is_active)

        self.client.force_login(self.owner)
        self.assertEqual(self.client.get(reverse("dashboard")).status_code, 200)

        # Wrong confirmation blocks delete
        self.client.force_login(self.operator)
        self.client.post(reverse("platform:tenant_delete", args=[self.shop.pk]), {"confirm_name": "Wrong"})
        self.assertTrue(Shop.objects.filter(pk=self.shop.pk).exists())

    def test_plan_override_limits_and_trial_conversion_revenue(self):
        sub = ShopSubscription.for_shop(self.shop)
        self.assertEqual(sub.plan, self.starter)
        self.assertFalse(has_entitlement(self.shop, "multi_store"))

        self.client.force_login(self.operator)
        # Apply override: upgrade plan to Pro + extra_users=2 + custom_price=1500 + 10% discount
        ov_res = self.client.post(reverse("platform:tenant_override_save", args=[self.shop.pk]), {
            "override_plan": self.pro.pk,
            "extra_users": "2",
            "extra_products": "100",
            "extra_stores": "1",
            "custom_price": "1500.00",
            "discount_pct": "10.00",
            "reason": "VIP onboarding deal",
        })
        self.assertEqual(ov_res.status_code, 302)
        self.assertTrue(has_entitlement(self.shop, "multi_store"))
        ov = SubscriptionOverride.active_for_shop(self.shop)
        self.assertIsNotNone(ov)
        self.assertEqual(ov.original_plan, self.starter)

        # Normalized MRR reflects 1500 * 0.90 = 1350.00
        metrics = build_overview_metrics(timezone.localdate() - timedelta(days=30), timezone.localdate())
        self.assertEqual(metrics["kpis"]["mrr"], Decimal("1350.00"))
        self.assertEqual(metrics["kpis"]["arr"], Decimal("16200.00"))

        # Revoke override -> reverts back to Starter limits
        self.client.post(reverse("platform:override_revoke", args=[ov.pk]))
        self.assertFalse(has_entitlement(self.shop, "multi_store"))

        # Trial extension & conversion creates paid invoice
        self.client.post(reverse("platform:tenant_trial_action", args=[self.shop.pk]), {
            "action": "extend", "days": "14", "reason": "Eval extension",
        })
        sub.refresh_from_db()
        self.assertEqual(sub.status, ShopSubscription.Status.TRIALING)
        self.client.post(reverse("platform:tenant_trial_action", args=[self.shop.pk]), {
            "action": "convert", "plan_id": self.pro.pk, "reason": "Converted paid",
        })
        sub.refresh_from_db()
        self.assertEqual(sub.status, ShopSubscription.Status.ACTIVE)
        self.assertTrue(BillingInvoice.objects.filter(shop=self.shop, status="paid").exists())

    def test_impersonation_read_only_guard_exit_and_audit(self):
        self.client.force_login(self.operator)
        res = self.client.post(reverse("platform:impersonate_tenant", args=[self.shop.pk]), {
            "reason": "Investigating invoice issue",
        })
        self.assertRedirects(res, reverse("dashboard"))
        imp = ImpersonationSession.objects.get(shop=self.shop, operator=self.operator)
        self.assertFalse(imp.allow_write)

        # Read-only banner shows on dashboard, POST mutations blocked, /platform/ blocked until exit
        dash = self.client.get(reverse("dashboard"))
        self.assertContains(dash, "Exit Impersonation")
        self.assertEqual(self.client.post(reverse("category_add"), {"name": "BlockedWrite"}).status_code, 403)
        self.assertEqual(self.client.get(reverse("platform:tenants")).status_code, 403)

        # Exit impersonation restores operator session & closes session log
        exit_res = self.client.post(reverse("platform:exit_impersonation"))
        self.assertRedirects(exit_res, reverse("platform:support"))
        imp.refresh_from_db()
        self.assertIsNotNone(imp.ended_at)
        self.assertTrue(PlatformAuditLog.objects.filter(action="impersonation.end").exists())

    def test_error_redaction_and_webhook_idempotent_retry(self):
        cleaned = redact_sensitive({
            "username": "alice",
            "password": "my-secret-password",
            "nested": {"api_key": "tok_live_999", "amount": 500},
        })
        self.assertEqual(cleaned["password"], "[REDACTED]")
        self.assertEqual(cleaned["nested"]["api_key"], "[REDACTED]")
        self.assertEqual(cleaned["nested"]["amount"], 500)

        err = capture_error_log(ValueError("Test billing failure"), shop=self.shop, severity=PlatformErrorLog.Severity.CRITICAL)
        self.client.force_login(self.operator)
        self.client.post(reverse("platform:error_resolve", args=[err.pk]), {"action": "resolve", "internal_notes": "Patched"})
        err.refresh_from_db()
        self.assertTrue(err.is_resolved)

        ev = WebhookEventLog.objects.create(
            event_id="wh_evt_101",
            idempotency_key="idem-101",
            shop=self.shop,
            provider="razorpay",
            event_type="invoice.paid",
            payload=redact_sensitive({"webhook_secret": "shh", "amount": 2499}),
            status=WebhookEventLog.Status.FAILED,
        )
        self.assertEqual(ev.payload["webhook_secret"], "[REDACTED]")
        self.client.post(reverse("platform:webhook_retry", args=[ev.pk]))
        ev.refresh_from_db()
        self.assertEqual(ev.status, WebhookEventLog.Status.SUCCESS)
        self.assertEqual(ev.retry_count, 1)

        # Duplicate retry is skipped idempotently
        _, msg = retry_webhook_event(ev.pk, self.operator)
        self.assertIn("skipped", msg.lower())
        ev.refresh_from_db()
        self.assertEqual(ev.retry_count, 1)

    def test_all_operator_pages_render_cleanly(self):
        err = capture_error_log(RuntimeError("Render check"), shop=self.shop)
        ev = WebhookEventLog.objects.create(
            event_id="wh_render_1", shop=self.shop, provider="stripe", event_type="ping", status="pending"
        )
        self.client.force_login(self.operator)
        urls = [
            reverse("platform:overview"),
            reverse("platform:overview") + "?range=12m",
            reverse("platform:tenants"),
            reverse("platform:tenant_detail", args=[self.shop.pk]),
            reverse("platform:subscriptions"),
            reverse("platform:plans"),
            reverse("platform:revenue"),
            reverse("platform:support"),
            reverse("platform:errors"),
            reverse("platform:error_detail", args=[err.pk]),
            reverse("platform:webhooks"),
            reverse("platform:webhook_detail", args=[ev.pk]),
            reverse("platform:audit"),
            reverse("platform:settings"),
        ]
        for u in urls:
            res = self.client.get(u)
            self.assertEqual(res.status_code, 200, f"Failed rendering {u}")

        sr = self.client.get(reverse("platform:search") + "?q=Beta")
        self.assertEqual(sr.status_code, 200)
        self.assertEqual(sr.json()["results"][0]["title"], "Beta Retail")
