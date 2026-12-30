import json
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse

from apps.accounts.models import User
from apps.catalog.models import Product
from apps.tenants.models import Shop
from .models import BillingInvoice, ShopSettings, ShopSubscription, SubscriptionPlan, SupportTicket
from .store_tests import StoreSettingsTests  # noqa: F401
from .doc_tests import DocumentCustomizationTests  # noqa: F401
from .totp import totp_code


class SettingsModuleTests(TestCase):
    def setUp(self):
        self.shop = Shop.objects.create(name="Artyflakes")
        self.other_shop = Shop.objects.create(name="Other Store")
        self.owner = User.objects.create_user(
            username="owner", email="owner@example.com", password="Password123!",
            shop=self.shop, role=User.Role.OWNER,
        )
        self.cashier = User.objects.create_user(
            username="cashier", email="cashier@example.com", password="Password123!",
            shop=self.shop, role=User.Role.CASHIER,
        )
        self.other_owner = User.objects.create_user(
            username="other_owner", email="other@example.com", password="Password123!",
            shop=self.other_shop, role=User.Role.OWNER,
        )

    def test_settings_pages_and_permissions(self):
        self.client.force_login(self.owner)
        for sec in ("general", "account", "users", "notifications", "security", "billing", "integrations", "backup", "support"):
            res = self.client.get(reverse("settings_section", args=[sec]))
            self.assertEqual(res.status_code, 200, f"Section {sec} failed")

        # Cashier cannot save shop-wide settings or manage users
        self.client.force_login(self.cashier)
        self.assertEqual(self.client.post(reverse("settings_save_general"), {"language": "en"}).status_code, 403)
        self.assertEqual(
            self.client.post(reverse("settings_manage_user"), data="{}", content_type="application/json").status_code,
            403,
        )
        # Cashier can access their own account & security sections
        self.assertEqual(self.client.get(reverse("settings_section", args=["account"])).status_code, 200)

    def test_general_notifications_and_integrations_save(self):
        self.client.force_login(self.owner)
        res = self.client.post(reverse("settings_save_general"), {
            "language": "en",
            "time_zone": "UTC",
            "date_format": "Y-m-d",
            "currency_code": "USD",
            "number_format": "en-US",
            "default_landing_page": "pos",
            "theme": "dark",
        })
        self.assertEqual(res.status_code, 200)
        s = ShopSettings.for_shop(self.shop)
        self.assertEqual((s.currency_symbol, s.theme, s.time_zone, s.default_landing_page), ("$", "dark", "UTC", "pos"))

        notif = self.client.post(reverse("settings_save_notifications"), {
            "notify_low_stock": "on",
            "notify_daily_summary": "on",
            "notify_in_app": "on",
        })
        self.assertEqual(notif.status_code, 200)
        s.refresh_from_db()
        self.assertTrue(s.notify_daily_summary)
        self.assertFalse(s.notify_new_order)

        old_key = s.api_key
        rot = self.client.post(reverse("settings_rotate_keys"), {"target": "api"})
        self.assertEqual(rot.status_code, 200)
        s.refresh_from_db()
        self.assertNotEqual(s.api_key, old_key)

    def test_language_switching_and_superadmin_language_access(self):
        self.client.force_login(self.owner)
        # Switch to default allowed Hindi and verify backend/HTML/Nav translation activates
        hi_res = self.client.post(reverse("settings_save_general"), {
            "language": "hi",
            "time_zone": "Asia/Kolkata",
            "date_format": "d M Y",
            "currency_code": "INR",
            "number_format": "en-IN",
            "default_landing_page": "dashboard",
            "theme": "light",
        })
        self.assertEqual(hi_res.status_code, 200)
        self.assertTrue(hi_res.json()["language_changed"])
        page = self.client.get(reverse("settings"))
        self.assertEqual(page["Content-Language"], "hi")
        self.assertContains(page, '<html lang="hi" dir="ltr"')
        self.assertContains(page, "डैशबोर्ड")

        # International language ('fr') is blocked until Superadmin grants access
        bad_fr = self.client.post(reverse("settings_save_general"), {
            "language": "fr",
            "time_zone": "Asia/Kolkata",
            "date_format": "d M Y",
            "currency_code": "INR",
            "number_format": "en-IN",
            "default_landing_page": "dashboard",
            "theme": "light",
        })
        self.assertEqual(bad_fr.status_code, 400)

        # Superadmin grants Arabic & French to self.shop only (other_shop stays default)
        superadmin = User.objects.create_user(
            username="plat_lang_admin", password="Password123!", is_platform_operator=True, is_superuser=True,
        )
        self.client.force_login(superadmin)
        grant = self.client.post(
            reverse("platform:tenant_language_access", args=[self.shop.pk]),
            {"allowed_languages": ["en", "ar", "fr"], "active_language": "ar"},
        )
        self.assertEqual(grant.status_code, 302)

        # Owner now gets Arabic (with RTL) & French unlocked while other_shop cannot select French
        self.client.force_login(self.owner)
        ar_page = self.client.get(reverse("settings"))
        self.assertContains(ar_page, '<html lang="ar" dir="rtl"')
        self.assertContains(ar_page, "لوحة التحكم")
        fr_res = self.client.post(reverse("settings_save_general"), {
            "language": "fr",
            "time_zone": "Europe/Paris",
            "date_format": "d M Y",
            "currency_code": "EUR",
            "number_format": "en-US",
            "default_landing_page": "dashboard",
            "theme": "light",
        })
        self.assertEqual(fr_res.status_code, 200)

        self.client.force_login(self.other_owner)
        self.assertEqual(
            self.client.post(reverse("settings_save_general"), {
                "language": "fr",
                "time_zone": "Asia/Kolkata",
                "date_format": "d M Y",
                "currency_code": "INR",
                "number_format": "en-IN",
                "default_landing_page": "dashboard",
                "theme": "light",
            }).status_code,
            400,
        )

        from apps.core.i18n import MAIN_LANGUAGES, SUPPORTED_LANGUAGES

        main_codes = [c for c, _ in MAIN_LANGUAGES]
        for sub in ("en-gb", "en-au", "es-ar", "pt-br", "ar-dz"):
            self.assertNotIn(sub, main_codes)
        main_names = [lbl.split(" (")[0].lower() for _, lbl in MAIN_LANGUAGES]
        self.assertEqual(main_names, sorted(main_names))
        all_names = [lbl.split(" (")[0].lower() for _, lbl in SUPPORTED_LANGUAGES]
        self.assertEqual(all_names, sorted(all_names))

        # Superadmin grants All World Languages ("*") to self.shop
        self.client.force_login(superadmin)
        grant_all = self.client.post(
            reverse("platform:tenant_language_access", args=[self.shop.pk]),
            {"allow_all_languages": "1", "active_language": "th"},
        )
        self.assertEqual(grant_all.status_code, 302)
        self.shop.settings.refresh_from_db()
        self.assertTrue(self.shop.settings.is_all_languages_enabled())
        self.assertIn("th", self.shop.settings.get_allowed_language_codes())
        self.assertIn("ko", self.shop.settings.get_allowed_language_codes())

        # Owner can switch to any world language (e.g., Thai or Korean), while other_shop remains restricted
        self.client.force_login(self.owner)
        ko_res = self.client.post(reverse("settings_save_general"), {
            "language": "ko",
            "time_zone": "Asia/Seoul",
            "date_format": "d M Y",
            "currency_code": "USD",
            "number_format": "en-US",
            "default_landing_page": "dashboard",
            "theme": "light",
        })
        self.assertEqual(ko_res.status_code, 200)
        ko_page = self.client.get(reverse("settings"))
        self.assertContains(ko_page, '<html lang="ko" dir="ltr"')
        self.assertContains(ko_page, "대시보드")

        pl_res = self.client.post(reverse("settings_save_general"), {
            "language": "pl",
            "time_zone": "Europe/Warsaw",
            "date_format": "d M Y",
            "currency_code": "EUR",
            "number_format": "en-US",
            "default_landing_page": "dashboard",
            "theme": "light",
        })
        self.assertEqual(pl_res.status_code, 200)
        self.assertTrue(pl_res.json().get("language_changed"))
        pl_page = self.client.get(reverse("settings"))
        self.assertContains(pl_page, '<html lang="pl" dir="ltr"')
        self.assertContains(pl_page, "Panel główny")
        self.assertContains(pl_page, "Ustawienia ogólne")
        pl_pos = self.client.get(reverse("pos"))
        self.assertContains(pl_pos, '<html lang="pl" dir="ltr"')
        self.assertContains(pl_pos, "Płatność (F9)")

        self.client.force_login(self.other_owner)
        self.assertEqual(
            self.client.post(reverse("settings_save_general"), {
                "language": "ko",
                "time_zone": "Asia/Kolkata",
                "date_format": "d M Y",
                "currency_code": "INR",
                "number_format": "en-IN",
                "default_landing_page": "dashboard",
                "theme": "light",
            }).status_code,
            400,
        )

    def test_user_management_custom_permissions_and_tenant_isolation(self):
        self.client.force_login(self.owner)
        # Create custom role user with only Reports permission
        res = self.client.post(
            reverse("settings_manage_user"),
            data=json.dumps({
                "action": "save",
                "username": "analyst",
                "email": "analyst@example.com",
                "password": "StrongPass123!",
                "role": "custom",
                "custom_role_name": "Analyst",
                "is_active": True,
                "permissions": {"reports": True, "sales": False},
            }),
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 200)
        analyst = User.objects.get(username="analyst")
        self.assertEqual(analyst.role_label, "Analyst")
        self.assertTrue(analyst.has_module_perm("reports"))
        self.assertFalse(analyst.has_module_perm("sales"))

        # Verify backend permission enforcement for custom user
        self.client.force_login(analyst)
        self.assertEqual(self.client.get(reverse("reports")).status_code, 200)
        self.assertEqual(self.client.get(reverse("sales")).status_code, 403)

        # Starter plan max_users = 3; creating 4th user should be rejected (403)
        self.client.force_login(self.owner)
        over = self.client.post(
            reverse("settings_manage_user"),
            data=json.dumps({
                "action": "save",
                "username": "fourth",
                "password": "StrongPass123!",
                "role": "cashier",
                "is_active": True,
                "permissions": {},
            }),
            content_type="application/json",
        )
        self.assertEqual(over.status_code, 403)

        # Cross-tenant isolation: other_owner cannot modify self.shop's cashier
        self.client.force_login(self.other_owner)
        cross = self.client.post(
            reverse("settings_manage_user"),
            data=json.dumps({"action": "delete", "id": self.cashier.pk}),
            content_type="application/json",
        )
        self.assertEqual(cross.status_code, 404)

    def test_2fa_setup_verify_and_login_flow(self):
        self.client.force_login(self.owner)
        setup = self.client.post(reverse("settings_security"), {"action": "totp_setup"})
        self.assertEqual(setup.status_code, 200)
        secret = setup.json()["secret"]

        code = totp_code(secret)
        en = self.client.post(reverse("settings_security"), {"action": "totp_enable", "code": code})
        self.assertEqual(en.status_code, 200)
        self.owner.refresh_from_db()
        self.assertTrue(self.owner.two_factor_enabled)

        # Logout and log back in -> requires 2FA verification
        self.client.logout()
        login_res = self.client.post(reverse("accounts:login"), {"username": "owner", "password": "Password123!"})
        self.assertRedirects(login_res, reverse("accounts:verify_2fa"))

        verify_res = self.client.post(reverse("accounts:verify_2fa"), {"code": totp_code(secret)})
        self.assertRedirects(verify_res, reverse("dashboard"))

    def test_subscription_upgrade_cancel_and_backend_enforcement(self):
        self.client.force_login(self.owner)
        up = self.client.post(reverse("settings_billing"), {
            "action": "change", "plan": "growth", "billing_cycle": "yearly",
        })
        self.assertEqual(up.status_code, 200)
        sub = ShopSubscription.for_shop(self.shop)
        self.assertEqual(sub.plan.code, "growth")
        self.assertEqual(BillingInvoice.objects.filter(shop=self.shop).count(), 1)
        inv = BillingInvoice.objects.get(shop=self.shop)
        self.assertEqual(self.client.get(reverse("settings_invoice", args=[inv.pk])).status_code, 200)

        # Cancel blocks adding new products on backend
        cancel = self.client.post(reverse("settings_billing"), {"action": "cancel"})
        self.assertEqual(cancel.status_code, 200)
        prod_res = self.client.post(reverse("product_add"), {
            "name": "Blocked Product", "sku": "BLK-1", "sell_price": "100", "cost_price": "50",
            "gst_rate": "0", "reorder_level": "1",
        })
        self.assertEqual(prod_res.status_code, 200)
        self.assertFalse(Product.objects.filter(shop=self.shop, sku="BLK-1").exists())

    def test_backup_export_owner_restore_and_support_ticket(self):
        Product.objects.create(shop=self.shop, name="Resin", sku="RES-1", sell_price="200")
        self.client.force_login(self.owner)
        json_res = self.client.get(reverse("settings_export", args=["json"]))
        self.assertEqual(json_res.status_code, 200)
        payload = json.loads(json_res.content)
        self.assertEqual(len(payload["products"]), 1)

        # Delete product then restore from backup JSON
        Product.objects.filter(shop=self.shop).delete()
        uploaded = SimpleUploadedFile("backup.json", json_res.content, content_type="application/json")
        restore_res = self.client.post(reverse("settings_restore"), {"backup_file": uploaded})
        self.assertEqual(restore_res.status_code, 200)
        self.assertTrue(Product.objects.filter(shop=self.shop, sku="RES-1").exists())

        # Support ticket creation
        t_res = self.client.post(reverse("settings_support"), {
            "kind": "support", "subject": "Printer setup", "message": "Need thermal width help",
        })
        self.assertEqual(t_res.status_code, 200)
        self.assertEqual(SupportTicket.objects.filter(shop=self.shop).count(), 1)

    def test_branch_scoped_user_assignment_and_manager_visibility(self):
        from apps.tenants.models import Store

        SubscriptionPlan.ensure_defaults()
        pro = SubscriptionPlan.objects.get(code="pro")
        sub = ShopSubscription.for_shop(self.shop)
        sub.plan = pro
        sub.save(update_fields=["plan"])

        main = Store.for_shop(self.shop)
        rajkot = Store.objects.create(shop=self.shop, name="Rajkot Branch", code="RJT", is_main=False)

        self.client.force_login(self.owner)
        # Owner creates Rajkot manager with user_management permission and Rajkot cashier
        r1 = self.client.post(
            reverse("settings_manage_user"),
            data=json.dumps({
                "action": "save",
                "username": "rjt_mgr",
                "password": "StrongPass123!",
                "role": "manager",
                "store_id": rajkot.pk,
                "is_active": True,
                "permissions": {"user_management": True, "sales": True},
            }),
            content_type="application/json",
        )
        self.assertEqual(r1.status_code, 200)
        rjt_mgr = User.objects.get(username="rjt_mgr")
        self.assertEqual(rjt_mgr.store_id, rajkot.pk)

        r2 = self.client.post(
            reverse("settings_manage_user"),
            data=json.dumps({
                "action": "save",
                "username": "rjt_cashier",
                "password": "StrongPass123!",
                "role": "cashier",
                "store_id": rajkot.pk,
                "is_active": True,
                "permissions": {"sales": True},
            }),
            content_type="application/json",
        )
        self.assertEqual(r2.status_code, 200)

        # Admin also sees ALL branches' users
        admin_u = User.objects.create_user(
            username="shop_admin", password="StrongPass123!", shop=self.shop, role=User.Role.ADMIN
        )
        self.client.force_login(admin_u)
        admin_page = self.client.get(reverse("settings_users"))
        admin_names = {u["username"] for u in json.loads(admin_page.context["staff_users_json"])}
        self.assertIn("rjt_mgr", admin_names)
        self.assertIn(self.cashier.username, admin_names)

        # Rajkot manager sees ONLY Rajkot branch users (not Main branch cashier or Owner)
        self.client.force_login(rjt_mgr)
        mgr_page = self.client.get(reverse("settings_users"))
        self.assertEqual(mgr_page.status_code, 200)
        mgr_names = {u["username"] for u in json.loads(mgr_page.context["staff_users_json"])}
        self.assertIn("rjt_cashier", mgr_names)
        self.assertNotIn(self.cashier.username, mgr_names)
        self.assertNotIn(self.owner.username, mgr_names)

        # Rajkot manager cannot switch to Main branch
        self.assertEqual(self.client.post(reverse("global_store_switch"), {"store_id": main.pk}).status_code, 403)

        # Rajkot manager cannot edit/delete/reset password for Main branch user or assign another branch
        self.assertEqual(
            self.client.post(
                reverse("settings_manage_user"),
                data=json.dumps({"action": "delete", "id": self.cashier.pk}),
                content_type="application/json",
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                reverse("settings_manage_user"),
                data=json.dumps({
                    "action": "save",
                    "username": "sneaky_main",
                    "password": "StrongPass123!",
                    "role": "cashier",
                    "store_id": main.pk,
                    "is_active": True,
                    "permissions": {},
                }),
                content_type="application/json",
            ).status_code,
            403,
        )
